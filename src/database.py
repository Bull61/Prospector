"""Camada de persistência SQLite do ProspectorLocal v2.

Responsabilidades:
- inicializar o esquema v2;
- migrar a base legada sem modificar o arquivo original;
- centralizar conexões SQLite e integridade referencial;
- oferecer operações de campanhas, leads, interações e jobs;
- manter adaptadores temporários para o app.py da versão anterior.

A nova base utiliza os nomes canônicos em inglês. Os adaptadores no final do
arquivo traduzem os campos antigos (nome_negocio, telefone, campaign etc.)
para permitir uma transição gradual do restante da aplicação.
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit

try:
    from config import (
        BACKUP_DIR,
        LEGACY_DB_PATH,
        V2_DB_PATH,
        logger,
    )
except ImportError:  # Permite execução isolada de testes ou scripts.
    import logging

    BASE_DIR = Path(__file__).resolve().parents[1]
    LEGACY_DB_PATH = BASE_DIR / "data" / "prospector.db"
    V2_DB_PATH = BASE_DIR / "instance" / "prospector.db"
    BACKUP_DIR = BASE_DIR / "data" / "backups"
    logger = logging.getLogger("ProspectorLocal.database")


# ---------------------------------------------------------------------------
# Constantes e exceções
# ---------------------------------------------------------------------------

SCHEMA_VERSION = 2
VALID_LEAD_STATUSES = {
    "novo",
    "qualificado",
    "contatado",
    "respondeu",
    "reuniao_agendada",
    "convertido",
    "perdido",
}
VALID_CAMPAIGN_STATUSES = {"active", "archived"}
VALID_JOB_STATUSES = {
    "pending",
    "running",
    "cancel_requested",
    "completed",
    "partial",
    "failed",
    "cancelled",
}


class DatabaseError(RuntimeError):
    """Erro geral da camada de persistência."""


class ValidationError(ValueError):
    """Dados incompatíveis com as regras do banco."""


class NotFoundError(LookupError):
    """Recurso solicitado não existe."""


class ConflictError(RuntimeError):
    """Operação conflita com uma restrição de integridade."""


# ---------------------------------------------------------------------------
# Utilitários
# ---------------------------------------------------------------------------

def utc_now() -> str:
    """Retorna timestamp UTC em ISO 8601, com sufixo Z."""
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _fold(value: Any) -> str:
    """Normaliza texto para comparação, preservando conteúdo original."""
    raw = unicodedata.normalize("NFKD", _text(value))
    without_accents = "".join(
        char for char in raw if not unicodedata.combining(char)
    )
    return re.sub(r"\s+", " ", without_accents).casefold().strip()


def normalize_phone(raw_phone: Any, default_country_code: str = "55") -> str | None:
    """Normaliza telefone para E.164 quando o número for reconhecível.

    Para números brasileiros sem DDI, exige DDD e número (10 ou 11 dígitos).
    Não tenta adivinhar DDD ausente. Números internacionais com 8 a 15 dígitos
    são preservados com sinal de +, desde que já tragam o código do país.
    """
    if raw_phone is None:
        return None

    digits = re.sub(r"\D", "", str(raw_phone))
    if not digits:
        return None

    if digits.startswith("00"):
        digits = digits[2:]

    if default_country_code == "55" and len(digits) in (10, 11):
        digits = "55" + digits

    if digits.startswith("55") and len(digits) in (12, 13):
        return f"+{digits}"

    if 8 <= len(digits) <= 15:
        # Só aceita como internacional quando já houver um código de país.
        # Números locais de 8/9 dígitos não são completados por suposição.
        if len(digits) > 11:
            return f"+{digits}"

    return None


def whatsapp_digits(phone_e164: str | None) -> str | None:
    if not phone_e164:
        return None
    digits = re.sub(r"\D", "", phone_e164)
    return digits or None


def normalize_instagram(value: Any) -> tuple[str | None, str | None]:
    """Retorna (URL canônica, handle) para um perfil público reconhecível."""
    raw = _text(value)
    if not raw:
        return None, None

    reserved = {
        "accounts", "about", "developer", "direct", "explore", "p",
        "reel", "reels", "stories", "tv", "web", "challenge",
    }

    candidate = raw
    if "instagram.com" in raw.casefold():
        parsed = urlsplit(raw if "://" in raw else f"https://{raw}")
        host = (parsed.hostname or "").casefold()
        if host not in {"instagram.com", "www.instagram.com"}:
            return None, None
        parts = [part for part in parsed.path.split("/") if part]
        if not parts:
            return None, None
        candidate = parts[0]
    else:
        candidate = candidate.lstrip("@").strip().split("/")[0]

    candidate = candidate.strip().lstrip("@").casefold()
    if candidate in reserved or not re.fullmatch(r"[a-z0-9._]{1,30}", candidate):
        return None, None

    return f"https://www.instagram.com/{candidate}/", candidate


def _dedupe_key(
    *,
    google_place_id: str | None,
    phone_e164: str | None,
    instagram_handle: str | None,
    name: str,
    address: str | None,
) -> str:
    if google_place_id:
        return f"place:{_text(google_place_id).casefold()}"
    if phone_e164:
        return f"phone:{phone_e164}"
    if instagram_handle:
        return f"instagram:{instagram_handle.casefold()}"

    normalized_name = _fold(name)
    normalized_address = _fold(address)
    return f"fallback:{normalized_name}|{normalized_address}"


def _json(value: Any) -> str:
    return json.dumps(value or {}, ensure_ascii=False, separators=(",", ":"))


def _row_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def _safe_int(value: Any, default: int | None = None) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# Conexões
# ---------------------------------------------------------------------------

@contextmanager
def get_db_connection(
    db_path: str | Path | None = None,
) -> Iterator[sqlite3.Connection]:
    """Abre conexão com FK, timeout e fechamento garantido.

    A conexão é commitada ao sair normalmente e sofre rollback quando ocorre
    uma exceção dentro do bloco `with`.
    """
    path = Path(db_path or V2_DB_PATH).expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)

    connection = sqlite3.connect(
        str(path),
        timeout=10,
        isolation_level="DEFERRED",
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 10000")

    try:
        with connection:
            yield connection
    finally:
        connection.close()


def _set_wal_mode(db_path: str | Path) -> None:
    path = Path(db_path).expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path), timeout=10)
    try:
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = NORMAL")
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# Esquema v2
# ---------------------------------------------------------------------------

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS app_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS campaigns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    niche TEXT NOT NULL DEFAULT '',
    location TEXT NOT NULL DEFAULT '',
    description TEXT,
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'archived')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_campaigns_status
    ON campaigns(status);
CREATE INDEX IF NOT EXISTS idx_campaigns_name
    ON campaigns(name COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS leads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    category TEXT,
    address TEXT,
    phone_raw TEXT,
    phone_e164 TEXT,
    instagram_url TEXT,
    instagram_handle TEXT,
    website_url TEXT,
    google_place_id TEXT,
    google_maps_url TEXT,
    status TEXT NOT NULL DEFAULT 'novo'
        CHECK (status IN (
            'novo', 'qualificado', 'contatado', 'respondeu',
            'reuniao_agendada', 'convertido', 'perdido'
        )),
    notes TEXT,
    dedupe_key TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'manual',
    legacy_id INTEGER,
    scraped_at TEXT,
    contacted_at TEXT,
    first_contacted_at TEXT,
    follow_up_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (campaign_id) REFERENCES campaigns(id) ON DELETE CASCADE
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_leads_campaign_dedupe
    ON leads(campaign_id, dedupe_key);
CREATE UNIQUE INDEX IF NOT EXISTS uq_leads_legacy_id
    ON leads(legacy_id) WHERE legacy_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_leads_campaign
    ON leads(campaign_id);
CREATE INDEX IF NOT EXISTS idx_leads_status
    ON leads(status);
CREATE INDEX IF NOT EXISTS idx_leads_campaign_status
    ON leads(campaign_id, status);
CREATE INDEX IF NOT EXISTS idx_leads_campaign_phone
    ON leads(campaign_id, phone_e164);
CREATE INDEX IF NOT EXISTS idx_leads_campaign_instagram
    ON leads(campaign_id, instagram_handle);
CREATE INDEX IF NOT EXISTS idx_leads_created_at
    ON leads(created_at);
CREATE INDEX IF NOT EXISTS idx_leads_name
    ON leads(name COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS scraping_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id INTEGER NOT NULL,
    niche TEXT NOT NULL,
    location TEXT NOT NULL,
    max_results INTEGER NOT NULL CHECK (max_results > 0),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN (
            'pending', 'running', 'cancel_requested', 'completed',
            'partial', 'failed', 'cancelled'
        )),
    processed_count INTEGER NOT NULL DEFAULT 0,
    inserted_count INTEGER NOT NULL DEFAULT 0,
    duplicate_count INTEGER NOT NULL DEFAULT 0,
    updated_count INTEGER NOT NULL DEFAULT 0,
    error_count INTEGER NOT NULL DEFAULT 0,
    with_instagram_count INTEGER NOT NULL DEFAULT 0,
    without_instagram_count INTEGER NOT NULL DEFAULT 0,
    with_phone_count INTEGER NOT NULL DEFAULT 0,
    progress_percent REAL NOT NULL DEFAULT 0,
    current_step TEXT,
    config_json TEXT NOT NULL DEFAULT '{}',
    error_message TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    FOREIGN KEY (campaign_id) REFERENCES campaigns(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_jobs_campaign
    ON scraping_jobs(campaign_id);
CREATE INDEX IF NOT EXISTS idx_jobs_status
    ON scraping_jobs(status);

CREATE TABLE IF NOT EXISTS scraping_job_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    level TEXT NOT NULL DEFAULT 'INFO',
    message TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (job_id) REFERENCES scraping_jobs(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_job_logs_job
    ON scraping_job_logs(job_id, id);

CREATE TABLE IF NOT EXISTS message_templates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id INTEGER,
    name TEXT NOT NULL,
    system_prompt TEXT NOT NULL,
    user_prompt TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (campaign_id) REFERENCES campaigns(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_templates_campaign
    ON message_templates(campaign_id, is_active);

CREATE TABLE IF NOT EXISTS message_drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id INTEGER NOT NULL UNIQUE,
    content TEXT NOT NULL,
    input_hash TEXT,
    template_version TEXT,
    provider TEXT,
    model TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (lead_id) REFERENCES leads(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS interactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id INTEGER NOT NULL,
    type TEXT NOT NULL,
    content TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY (lead_id) REFERENCES leads(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_interactions_lead
    ON interactions(lead_id, created_at);
"""


def _create_schema(db_path: str | Path) -> None:
    with get_db_connection(db_path) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        connection.execute(
            "INSERT INTO app_meta(key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
            "updated_at = excluded.updated_at",
            ("schema_version", str(SCHEMA_VERSION), utc_now()),
        )


# ---------------------------------------------------------------------------
# Migração v1 -> v2
# ---------------------------------------------------------------------------

LEGACY_COLUMN_ALIASES = {
    "id": ("id",),
    "name": ("nome_negocio", "name", "business_name", "nome"),
    "phone": ("telefone", "phone", "phone_raw"),
    "instagram": ("instagram_handle", "instagram", "instagram_url"),
    "niche": ("nicho_busca", "niche", "categoria"),
    "location": ("endereco_busca", "location", "address", "endereco"),
    "campaign": ("campaign", "campaign_name", "campanha"),
    "status": ("status_funil", "status"),
    "scraped_at": ("data_raspagem", "scraped_at", "created_at"),
    "contacted_at": ("data_contato", "contacted_at"),
    "first_contacted_at": ("data_contato_1", "first_contacted_at"),
    "follow_up_at": ("data_contato_2", "follow_up_at"),
}


def _pick(row: dict[str, Any], alias_key: str, default: Any = None) -> Any:
    for key in LEGACY_COLUMN_ALIASES[alias_key]:
        if key in row and row[key] is not None:
            return row[key]
    return default


def _backup_database(source_path: Path) -> Path:
    """Cria backup consistente usando a API nativa de backup do SQLite."""
    BACKUP_DIR_PATH = Path(BACKUP_DIR)
    BACKUP_DIR_PATH.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = BACKUP_DIR_PATH / f"prospector_v1_backup_{timestamp}.db"

    source = sqlite3.connect(str(source_path), timeout=10)
    destination = sqlite3.connect(str(backup_path), timeout=10)
    try:
        source.backup(destination)
    finally:
        destination.close()
        source.close()

    return backup_path


def _legacy_table_rows(source_path: Path) -> tuple[list[dict[str, Any]], set[str]]:
    uri = f"file:{source_path.as_posix()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=10)
    connection.row_factory = sqlite3.Row
    try:
        table = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='leads'"
        ).fetchone()
        if not table:
            return [], set()

        columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(leads)").fetchall()
        }
        rows = [dict(row) for row in connection.execute("SELECT * FROM leads")]
        return rows, columns
    finally:
        connection.close()


def _legacy_status(value: Any) -> str:
    status = _fold(value).replace(" ", "_")
    mapping = {
        "": "novo",
        "novo": "novo",
        "qualificado": "qualificado",
        "contatado": "contatado",
        "contatado_2": "contatado",
        "respondeu": "respondeu",
        "reuniao_agendada": "reuniao_agendada",
        "convertido": "convertido",
        "perdido": "perdido",
        "descartado": "perdido",
    }
    return mapping.get(status, "novo")


def migrate_legacy_database(
    source_path: str | Path | None = None,
    target_path: str | Path | None = None,
) -> dict[str, Any]:
    """Migra registros legados para o banco v2 sem alterar a origem.

    A migração é idempotente: o resultado fica registrado em app_meta. A base
    original é aberta em modo somente leitura e recebe backup antes da cópia.
    """
    source = Path(source_path or LEGACY_DB_PATH).expanduser().resolve()
    target = Path(target_path or V2_DB_PATH).expanduser().resolve()

    if not source.exists() or source == target:
        return {
            "success": True,
            "skipped": True,
            "reason": "Base legada inexistente ou igual à base de destino.",
            "campaigns_migrated": 0,
            "leads_migrated": 0,
        }

    with get_db_connection(target) as connection:
        marker = connection.execute(
            "SELECT value FROM app_meta WHERE key = 'legacy_migration_completed'"
        ).fetchone()
        if marker:
            try:
                previous_report = json.loads(marker["value"])
                previous_report["skipped"] = True
                previous_report["reason"] = "Migração legada já registrada; nenhuma cópia foi repetida."
                return previous_report
            except (TypeError, json.JSONDecodeError):
                return {
                    "success": True,
                    "skipped": True,
                    "reason": "Migração legada já registrada.",
                }

    rows, columns = _legacy_table_rows(source)
    if not columns:
        return {
            "success": True,
            "skipped": True,
            "reason": "A base legada não possui a tabela leads.",
            "campaigns_migrated": 0,
            "leads_migrated": 0,
        }

    required_name = any(
        alias in columns for alias in LEGACY_COLUMN_ALIASES["name"]
    )
    if not required_name:
        raise DatabaseError(
            "A tabela leads da base legada não possui uma coluna de nome reconhecida. "
            "A migração foi interrompida sem modificar a base original."
        )

    backup_path = _backup_database(source)
    report: dict[str, Any] = {
        "success": False,
        "skipped": False,
        "source_database": str(source),
        "backup_database": str(backup_path),
        "target_database": str(target),
        "campaigns_migrated": 0,
        "leads_migrated": 0,
        "duplicates_merged": 0,
        "records_without_phone": 0,
        "records_without_instagram": 0,
        "records_with_conflicts": 0,
        "errors": 0,
    }

    now = utc_now()
    campaign_cache: dict[str, int] = {}
    campaign_info: dict[str, dict[str, str]] = {}

    # Primeiro agrega os dados mínimos por campanha sem pressupor que todas
    # as linhas legadas tenham nicho/local preenchidos.
    for row in rows:
        raw_campaign = _text(_pick(row, "campaign", "Campanha importada"))
        campaign_name = raw_campaign or "Campanha importada"
        key = _fold(campaign_name)
        info = campaign_info.setdefault(
            key,
            {"name": campaign_name, "niche": "", "location": ""},
        )
        if not info["niche"]:
            info["niche"] = _text(_pick(row, "niche"))
        if not info["location"]:
            info["location"] = _text(_pick(row, "location"))

    try:
        with get_db_connection(target) as connection:
            for key, info in campaign_info.items():
                existing = connection.execute(
                    "SELECT id FROM campaigns WHERE name = ? COLLATE NOCASE "
                    "ORDER BY id LIMIT 1",
                    (info["name"],),
                ).fetchone()
                if existing:
                    campaign_cache[key] = int(existing["id"])
                    continue

                cursor = connection.execute(
                    "INSERT INTO campaigns "
                    "(name, niche, location, description, status, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, 'active', ?, ?)",
                    (
                        info["name"], info["niche"], info["location"],
                        "Campanha importada da versão anterior.", now, now,
                    ),
                )
                campaign_cache[key] = int(cursor.lastrowid)
                report["campaigns_migrated"] += 1

            for old in rows:
                name = _text(_pick(old, "name"))
                if not name:
                    report["errors"] += 1
                    report["records_with_conflicts"] += 1
                    continue

                raw_campaign = _text(_pick(old, "campaign", "Campanha importada"))
                campaign_key = _fold(raw_campaign or "Campanha importada")
                campaign_id = campaign_cache[campaign_key]

                phone_raw = _text(_pick(old, "phone")) or None
                phone_e164 = normalize_phone(phone_raw)
                if not phone_e164:
                    report["records_without_phone"] += 1

                instagram_input = _pick(old, "instagram")
                instagram_url, instagram_handle = normalize_instagram(
                    instagram_input
                )
                if not instagram_handle:
                    report["records_without_instagram"] += 1

                niche = _text(_pick(old, "niche")) or None
                address = _text(_pick(old, "location")) or None
                status = _legacy_status(_pick(old, "status"))
                legacy_id = _safe_int(_pick(old, "id"))
                scraped_at = _text(_pick(old, "scraped_at")) or now
                contacted_at = _text(_pick(old, "contacted_at")) or None
                first_contacted_at = (
                    _text(_pick(old, "first_contacted_at")) or None
                )
                follow_up_at = _text(_pick(old, "follow_up_at")) or None

                key_value = _dedupe_key(
                    google_place_id=None,
                    phone_e164=phone_e164,
                    instagram_handle=instagram_handle,
                    name=name,
                    address=address,
                )

                # Não funde automaticamente registros legados apenas porque
                # compartilham telefone/Instagram: preserva-se cada ID antigo.
                # O serviço de deduplicação da v2 decidirá colisões em novas
                # coletas; conflitos do legado recebem uma chave rastreável.
                duplicate_key = connection.execute(
                    "SELECT id, name FROM leads "
                    "WHERE campaign_id = ? AND dedupe_key = ? LIMIT 1",
                    (campaign_id, key_value),
                ).fetchone()
                if duplicate_key:
                    old_normalized = _fold(duplicate_key["name"])
                    if old_normalized == _fold(name) and address:
                        report["duplicates_merged"] += 1
                        existing_id = int(duplicate_key["id"])
                        connection.execute(
                            "UPDATE leads SET "
                            "phone_raw = COALESCE(NULLIF(phone_raw, ''), ?), "
                            "phone_e164 = COALESCE(phone_e164, ?), "
                            "instagram_url = COALESCE(instagram_url, ?), "
                            "instagram_handle = COALESCE(instagram_handle, ?), "
                            "address = COALESCE(address, ?), "
                            "updated_at = ? WHERE id = ?",
                            (
                                phone_raw, phone_e164, instagram_url,
                                instagram_handle, address, now, existing_id,
                            ),
                        )
                        continue

                    key_value = f"legacy:{legacy_id or 'row'}:{key_value}"
                    report["records_with_conflicts"] += 1

                # Preserva o identificador original sempre que possível.
                if legacy_id is not None:
                    connection.execute(
                        """INSERT INTO leads (
                            id, campaign_id, name, category, address,
                            phone_raw, phone_e164, instagram_url,
                            instagram_handle, status, dedupe_key, source,
                            legacy_id, scraped_at, contacted_at,
                            first_contacted_at, follow_up_at,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'legacy', ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            legacy_id, campaign_id, name, niche, address,
                            phone_raw, phone_e164, instagram_url,
                            instagram_handle, status, key_value, legacy_id,
                            scraped_at, contacted_at, first_contacted_at,
                            follow_up_at, scraped_at, now,
                        ),
                    )
                else:
                    connection.execute(
                        """INSERT INTO leads (
                            campaign_id, name, category, address,
                            phone_raw, phone_e164, instagram_url,
                            instagram_handle, status, dedupe_key, source,
                            scraped_at, contacted_at, first_contacted_at,
                            follow_up_at, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'legacy', ?, ?, ?, ?, ?, ?)""",
                        (
                            campaign_id, name, niche, address,
                            phone_raw, phone_e164, instagram_url,
                            instagram_handle, status, key_value,
                            scraped_at, contacted_at, first_contacted_at,
                            follow_up_at, scraped_at, now,
                        ),
                    )

                new_lead_id = legacy_id
                if new_lead_id is None:
                    new_lead_id = int(connection.execute(
                        "SELECT last_insert_rowid()"
                    ).fetchone()[0])

                # Registra contatos legados no histórico, sem inventar envio.
                if first_contacted_at:
                    connection.execute(
                        "INSERT INTO interactions "
                        "(lead_id, type, content, metadata_json, created_at) "
                        "VALUES (?, 'legacy_contact', ?, ?, ?)",
                        (
                            new_lead_id,
                            "Data de primeiro contato importada da versão anterior.",
                            _json({"source_field": "data_contato_1"}),
                            first_contacted_at,
                        ),
                    )
                if follow_up_at:
                    connection.execute(
                        "INSERT INTO interactions "
                        "(lead_id, type, content, metadata_json, created_at) "
                        "VALUES (?, 'legacy_follow_up', ?, ?, ?)",
                        (
                            new_lead_id,
                            "Data de follow-up importada da versão anterior.",
                            _json({"source_field": "data_contato_2"}),
                            follow_up_at,
                        ),
                    )

                report["leads_migrated"] += 1

            report["success"] = True
            connection.execute(
                "INSERT INTO app_meta(key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
                "updated_at = excluded.updated_at",
                ("legacy_migration_completed", _json(report), utc_now()),
            )

    except sqlite3.IntegrityError as exc:
        raise ConflictError(
            f"Conflito de integridade durante a migração. "
            f"A transação foi revertida; backup preservado em {backup_path}. "
            f"Detalhe: {exc}"
        ) from exc
    except sqlite3.Error as exc:
        raise DatabaseError(
            f"Falha ao migrar a base legada. A transação foi revertida; "
            f"backup preservado em {backup_path}. Detalhe: {exc}"
        ) from exc

    logger.info(
        "Migração legada concluída: %s campanhas e %s leads.",
        report["campaigns_migrated"],
        report["leads_migrated"],
    )
    return report


def init_db() -> dict[str, Any]:
    """Inicializa o banco v2 e executa a migração legada uma única vez."""
    target = Path(V2_DB_PATH).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    _set_wal_mode(target)
    _create_schema(target)
    report = migrate_legacy_database(LEGACY_DB_PATH, target)
    logger.info("Banco v2 inicializado em %s", target)
    return report


# ---------------------------------------------------------------------------
# Campanhas
# ---------------------------------------------------------------------------

def create_campaign(data: dict[str, Any]) -> dict[str, Any]:
    name = _text(data.get("name"))
    if not name:
        raise ValidationError("O nome da campanha é obrigatório.")

    now = utc_now()
    with get_db_connection() as connection:
        cursor = connection.execute(
            """INSERT INTO campaigns
            (name, niche, location, description, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, 'active', ?, ?)""",
            (
                name,
                _text(data.get("niche")),
                _text(data.get("location")),
                _text(data.get("description")) or None,
                now,
                now,
            ),
        )
        row = connection.execute(
            "SELECT * FROM campaigns WHERE id = ?", (cursor.lastrowid,)
        ).fetchone()
        return dict(row)


def get_campaign(campaign_id: int) -> dict[str, Any] | None:
    with get_db_connection() as connection:
        row = connection.execute(
            """SELECT c.*,
                (SELECT COUNT(*) FROM leads l WHERE l.campaign_id = c.id) AS lead_count
               FROM campaigns c WHERE c.id = ?""",
            (campaign_id,),
        ).fetchone()
        return _row_dict(row)


def list_campaigns(
    status: str | None = None,
    search: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []

    if status:
        if status not in VALID_CAMPAIGN_STATUSES:
            raise ValidationError("Status de campanha inválido.")
        clauses.append("c.status = ?")
        params.append(status)

    if search and search.strip():
        clauses.append("(c.name LIKE ? OR c.niche LIKE ? OR c.location LIKE ?)")
        pattern = f"%{search.strip()}%"
        params.extend([pattern, pattern, pattern])

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"""SELECT c.*,
        (SELECT COUNT(*) FROM leads l WHERE l.campaign_id = c.id) AS lead_count
        FROM campaigns c {where} ORDER BY c.created_at DESC, c.id DESC"""

    with get_db_connection() as connection:
        return [dict(row) for row in connection.execute(sql, params).fetchall()]


def update_campaign(campaign_id: int, fields: dict[str, Any]) -> dict[str, Any] | None:
    allowed = {"name", "niche", "location", "description", "status"}
    updates = {key: value for key, value in fields.items() if key in allowed}
    if not updates:
        raise ValidationError("Nenhum campo válido foi informado.")

    if "name" in updates and not _text(updates["name"]):
        raise ValidationError("O nome da campanha não pode ficar vazio.")
    if "status" in updates and updates["status"] not in VALID_CAMPAIGN_STATUSES:
        raise ValidationError("Status de campanha inválido.")

    updates["updated_at"] = utc_now()
    assignments = ", ".join(f"{column} = ?" for column in updates)
    params = list(updates.values()) + [campaign_id]

    with get_db_connection() as connection:
        cursor = connection.execute(
            f"UPDATE campaigns SET {assignments} WHERE id = ?", params
        )
        if cursor.rowcount == 0:
            return None
        row = connection.execute(
            "SELECT * FROM campaigns WHERE id = ?", (campaign_id,)
        ).fetchone()
        return dict(row)


def archive_campaign(campaign_id: int) -> bool:
    return update_campaign(campaign_id, {"status": "archived"}) is not None


def restore_campaign(campaign_id: int) -> bool:
    return update_campaign(campaign_id, {"status": "active"}) is not None


def delete_campaign(campaign_id: int) -> dict[str, int] | None:
    with get_db_connection() as connection:
        exists = connection.execute(
            "SELECT id FROM campaigns WHERE id = ?", (campaign_id,)
        ).fetchone()
        if not exists:
            return None
        lead_count = connection.execute(
            "SELECT COUNT(*) FROM leads WHERE campaign_id = ?", (campaign_id,)
        ).fetchone()[0]
        job_count = connection.execute(
            "SELECT COUNT(*) FROM scraping_jobs WHERE campaign_id = ?", (campaign_id,)
        ).fetchone()[0]
        connection.execute("DELETE FROM campaigns WHERE id = ?", (campaign_id,))
        return {"deleted_leads": int(lead_count), "deleted_jobs": int(job_count)}


def get_campaign_by_name(name: str) -> dict[str, Any] | None:
    with get_db_connection() as connection:
        row = connection.execute(
            "SELECT * FROM campaigns WHERE name = ? COLLATE NOCASE ORDER BY id LIMIT 1",
            (_text(name),),
        ).fetchone()
        return _row_dict(row)


# ---------------------------------------------------------------------------
# Leads: criação, consulta, deduplicação e atualização
# ---------------------------------------------------------------------------

def _normalize_lead_payload(data: dict[str, Any]) -> dict[str, Any]:
    name = _text(data.get("name") or data.get("nome_negocio"))
    if not name:
        raise ValidationError("O nome do estabelecimento é obrigatório.")

    raw_phone = data.get("phone_raw", data.get("phone", data.get("telefone")))
    phone_raw = _text(raw_phone) or None
    phone_e164 = normalize_phone(phone_raw)

    instagram_input = (
        data.get("instagram_url")
        or data.get("instagram_handle")
        or data.get("instagram")
    )
    instagram_url, instagram_handle = normalize_instagram(instagram_input)

    place_id = _text(data.get("google_place_id")) or None
    address = _text(data.get("address") or data.get("endereco_busca")) or None
    category = _text(data.get("category") or data.get("nicho_busca")) or None

    return {
        "name": name,
        "category": category,
        "address": address,
        "phone_raw": phone_raw,
        "phone_e164": phone_e164,
        "instagram_url": instagram_url,
        "instagram_handle": instagram_handle,
        "website_url": _text(data.get("website_url")) or None,
        "google_place_id": place_id,
        "google_maps_url": _text(data.get("google_maps_url")) or None,
        "status": data.get("status") or data.get("status_funil") or "novo",
        "notes": _text(data.get("notes")) or None,
        "source": _text(data.get("source")) or "manual",
    }


def _find_existing_lead(
    connection: sqlite3.Connection,
    campaign_id: int,
    lead: dict[str, Any],
    key_value: str,
) -> sqlite3.Row | None:
    checks: list[tuple[str, Any]] = []
    if lead.get("google_place_id"):
        checks.append(("google_place_id", lead["google_place_id"]))
    if lead.get("phone_e164"):
        checks.append(("phone_e164", lead["phone_e164"]))
    if lead.get("instagram_handle"):
        checks.append(("instagram_handle", lead["instagram_handle"]))

    for column, value in checks:
        row = connection.execute(
            f"SELECT * FROM leads WHERE campaign_id = ? AND {column} = ? LIMIT 1",
            (campaign_id, value),
        ).fetchone()
        if row:
            return row

    row = connection.execute(
        "SELECT * FROM leads WHERE campaign_id = ? AND dedupe_key = ? LIMIT 1",
        (campaign_id, key_value),
    ).fetchone()
    if row:
        return row

    # Comparação conservadora por nome e endereço somente quando não existe
    # identificador forte no candidato.
    if not any(lead.get(key) for key in (
        "google_place_id", "phone_e164", "instagram_handle"
    )):
        rows = connection.execute(
            "SELECT * FROM leads WHERE campaign_id = ?",
            (campaign_id,),
        ).fetchall()
        target_name = _fold(lead["name"])
        target_address = _fold(lead.get("address"))
        for candidate in rows:
            if _fold(candidate["name"]) == target_name:
                candidate_address = _fold(candidate["address"])
                if not target_address or not candidate_address or target_address == candidate_address:
                    return candidate

    return None


def _enrich_existing_lead(
    connection: sqlite3.Connection,
    existing: sqlite3.Row,
    lead: dict[str, Any],
    new_key: str,
) -> bool:
    fields = (
        "category", "address", "phone_raw", "phone_e164",
        "instagram_url", "instagram_handle", "website_url",
        "google_place_id", "google_maps_url",
    )
    updates: dict[str, Any] = {}
    for field in fields:
        old_value = existing[field]
        new_value = lead.get(field)
        if (old_value is None or str(old_value).strip() == "") and new_value:
            updates[field] = new_value

    if not updates:
        return False

    # Só substitui uma chave fallback por identificador forte se não houver
    # conflito de unicidade. Em caso de conflito, mantém a chave existente.
    if existing["dedupe_key"].startswith("fallback:"):
        try:
            updates["dedupe_key"] = new_key
        except Exception:
            pass

    updates["updated_at"] = utc_now()
    assignments = ", ".join(f"{column} = ?" for column in updates)
    params = list(updates.values()) + [existing["id"]]
    try:
        connection.execute(
            f"UPDATE leads SET {assignments} WHERE id = ?", params
        )
    except sqlite3.IntegrityError:
        updates.pop("dedupe_key", None)
        if not updates:
            return False
        assignments = ", ".join(f"{column} = ?" for column in updates)
        params = list(updates.values()) + [existing["id"]]
        connection.execute(
            f"UPDATE leads SET {assignments} WHERE id = ?", params
        )
    return True


def create_lead(data: dict[str, Any]) -> dict[str, Any]:
    """Cria lead; se já existir, enriquece campos vazios sem duplicar."""
    lead = _normalize_lead_payload(data)
    if lead["status"] not in VALID_LEAD_STATUSES:
        raise ValidationError("Status do lead inválido.")

    campaign_id = _safe_int(data.get("campaign_id"))
    if campaign_id is None:
        campaign_name = _text(data.get("campaign") or data.get("campaign_name"))
        if not campaign_name:
            raise ValidationError("campaign_id é obrigatório.")
        campaign = get_campaign_by_name(campaign_name)
        if not campaign:
            campaign = create_campaign({
                "name": campaign_name,
                "niche": lead.get("category") or "",
                "location": lead.get("address") or "",
            })
        campaign_id = int(campaign["id"])

    now = utc_now()
    key_value = _dedupe_key(
        google_place_id=lead["google_place_id"],
        phone_e164=lead["phone_e164"],
        instagram_handle=lead["instagram_handle"],
        name=lead["name"],
        address=lead["address"],
    )

    with get_db_connection() as connection:
        campaign = connection.execute(
            "SELECT id FROM campaigns WHERE id = ?", (campaign_id,)
        ).fetchone()
        if not campaign:
            raise NotFoundError("Campanha não encontrada.")

        existing = _find_existing_lead(
            connection, campaign_id, lead, key_value
        )
        if existing:
            enriched = _enrich_existing_lead(
                connection, existing, lead, key_value
            )
            return {
                "id": int(existing["id"]),
                "created": False,
                "updated": enriched,
                "duplicate": True,
            }

        try:
            cursor = connection.execute(
                """INSERT INTO leads (
                    campaign_id, name, category, address,
                    phone_raw, phone_e164, instagram_url, instagram_handle,
                    website_url, google_place_id, google_maps_url,
                    status, notes, dedupe_key, source,
                    scraped_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    campaign_id, lead["name"], lead["category"], lead["address"],
                    lead["phone_raw"], lead["phone_e164"], lead["instagram_url"],
                    lead["instagram_handle"], lead["website_url"],
                    lead["google_place_id"], lead["google_maps_url"],
                    lead["status"], lead["notes"], key_value, lead["source"],
                    now if lead["source"] == "google_maps" else None,
                    now, now,
                ),
            )
            return {
                "id": int(cursor.lastrowid),
                "created": True,
                "updated": False,
                "duplicate": False,
            }
        except sqlite3.IntegrityError as exc:
            # Protege contra corrida entre duas tentativas de inserção.
            existing = connection.execute(
                "SELECT id FROM leads WHERE campaign_id = ? AND dedupe_key = ?",
                (campaign_id, key_value),
            ).fetchone()
            if existing:
                return {
                    "id": int(existing["id"]),
                    "created": False,
                    "updated": False,
                    "duplicate": True,
                }
            raise ConflictError(f"Conflito ao inserir lead: {exc}") from exc


def get_lead(lead_id: int) -> dict[str, Any] | None:
    with get_db_connection() as connection:
        row = connection.execute(
            """SELECT l.*, c.name AS campaign_name
               FROM leads l JOIN campaigns c ON c.id = l.campaign_id
               WHERE l.id = ?""",
            (lead_id,),
        ).fetchone()
        return _row_dict(row)


def list_leads(
    filters: dict[str, Any] | None = None,
    page: int = 1,
    per_page: int = 50,
    sort: str = "created_at",
    order: str = "desc",
) -> dict[str, Any]:
    filters = filters or {}
    page = max(1, int(page))
    per_page = min(max(1, int(per_page)), 200)

    allowed_sort = {
        "name", "status", "created_at", "updated_at", "phone_e164"
    }
    if sort not in allowed_sort:
        raise ValidationError("Campo de ordenação inválido.")
    if order.lower() not in {"asc", "desc"}:
        raise ValidationError("Ordem de classificação inválida.")

    clauses: list[str] = []
    params: list[Any] = []

    campaign_id = _safe_int(filters.get("campaign_id"))
    if campaign_id is not None:
        clauses.append("l.campaign_id = ?")
        params.append(campaign_id)

    status = filters.get("status")
    if status:
        if status not in VALID_LEAD_STATUSES:
            raise ValidationError("Status do lead inválido.")
        clauses.append("l.status = ?")
        params.append(status)

    search = _text(filters.get("search"))
    if search:
        clauses.append(
            "(l.name LIKE ? OR l.phone_raw LIKE ? OR "
            "l.instagram_handle LIKE ? OR l.address LIKE ?)"
        )
        pattern = f"%{search}%"
        params.extend([pattern, pattern, pattern, pattern])

    niche = _text(filters.get("niche"))
    if niche:
        clauses.append("l.category LIKE ?")
        params.append(f"%{niche}%")

    location = _text(filters.get("location"))
    if location:
        clauses.append("l.address LIKE ?")
        params.append(f"%{location}%")

    has_instagram = filters.get("has_instagram")
    if has_instagram is not None:
        truthy = str(has_instagram).lower() in {"1", "true", "yes"}
        clauses.append(
            "l.instagram_handle IS NOT NULL AND l.instagram_handle <> ''"
            if truthy else
            "(l.instagram_handle IS NULL OR l.instagram_handle = '')"
        )

    has_phone = filters.get("has_phone")
    if has_phone is not None:
        truthy = str(has_phone).lower() in {"1", "true", "yes"}
        clauses.append(
            "l.phone_e164 IS NOT NULL AND l.phone_e164 <> ''"
            if truthy else
            "(l.phone_e164 IS NULL OR l.phone_e164 = '')"
        )

    date_from = _text(filters.get("date_from"))
    if date_from:
        clauses.append("substr(l.created_at, 1, 10) >= ?")
        params.append(date_from)
    date_to = _text(filters.get("date_to"))
    if date_to:
        clauses.append("substr(l.created_at, 1, 10) <= ?")
        params.append(date_to)

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with get_db_connection() as connection:
        total = connection.execute(
            f"SELECT COUNT(*) FROM leads l {where}", params
        ).fetchone()[0]
        offset = (page - 1) * per_page
        rows = connection.execute(
            f"""SELECT l.*, c.name AS campaign_name
                FROM leads l JOIN campaigns c ON c.id = l.campaign_id
                {where}
                ORDER BY l.{sort} {order.upper()}, l.id DESC
                LIMIT ? OFFSET ?""",
            params + [per_page, offset],
        ).fetchall()

    return {
        "items": [dict(row) for row in rows],
        "pagination": {
            "page": page,
            "per_page": per_page,
            "total": int(total),
            "pages": (int(total) + per_page - 1) // per_page,
        },
    }


def update_lead_fields(lead_id: int, fields: dict[str, Any]) -> dict[str, Any] | None:
    aliases = {
        "nome_negocio": "name",
        "telefone": "phone_raw",
        "instagram_handle": "instagram_handle",
        "status_funil": "status",
        "nicho_busca": "category",
        "endereco_busca": "address",
    }
    normalized_fields = {aliases.get(key, key): value for key, value in fields.items()}
    allowed = {
        "name", "category", "address", "phone_raw", "instagram_url",
        "instagram_handle", "website_url", "google_place_id", "google_maps_url",
        "status", "notes",
    }
    updates = {
        key: value for key, value in normalized_fields.items() if key in allowed
    }
    if not updates:
        raise ValidationError("Nenhum campo válido foi informado.")

    if "name" in updates and not _text(updates["name"]):
        raise ValidationError("O nome do lead não pode ficar vazio.")

    if "status" in updates:
        if updates["status"] not in VALID_LEAD_STATUSES:
            raise ValidationError("Status do lead inválido.")

    if "phone_raw" in updates:
        updates["phone_raw"] = _text(updates["phone_raw"]) or None
        updates["phone_e164"] = normalize_phone(updates["phone_raw"])

    if "instagram_handle" in updates or "instagram_url" in updates:
        raw_instagram = updates.get("instagram_url") or updates.get("instagram_handle")
        instagram_url, instagram_handle = normalize_instagram(raw_instagram)
        updates["instagram_url"] = instagram_url
        updates["instagram_handle"] = instagram_handle

    with get_db_connection() as connection:
        current = connection.execute(
            "SELECT * FROM leads WHERE id = ?", (lead_id,)
        ).fetchone()
        if not current:
            return None

        identity_fields = {
            "name", "address", "phone_e164", "instagram_handle", "google_place_id"
        }
        if identity_fields.intersection(updates):
            merged = dict(current)
            merged.update(updates)
            updates["dedupe_key"] = _dedupe_key(
                google_place_id=merged.get("google_place_id"),
                phone_e164=merged.get("phone_e164"),
                instagram_handle=merged.get("instagram_handle"),
                name=merged.get("name") or "",
                address=merged.get("address"),
            )

        updates["updated_at"] = utc_now()
        previous_status = current["status"]
        assignments = ", ".join(f"{column} = ?" for column in updates)
        params = list(updates.values()) + [lead_id]
        try:
            connection.execute(
                f"UPDATE leads SET {assignments} WHERE id = ?", params
            )
        except sqlite3.IntegrityError as exc:
            raise ConflictError(
                "A alteração criaria uma duplicidade na campanha."
            ) from exc

        if "status" in updates and updates["status"] != previous_status:
            connection.execute(
                """INSERT INTO interactions
                (lead_id, type, content, metadata_json, created_at)
                VALUES (?, 'status_changed', ?, ?, ?)""",
                (
                    lead_id,
                    f"Status alterado de {previous_status} para {updates['status']}.",
                    _json({"from": previous_status, "to": updates["status"]}),
                    utc_now(),
                ),
            )

        row = connection.execute(
            """SELECT l.*, c.name AS campaign_name
               FROM leads l JOIN campaigns c ON c.id = l.campaign_id
               WHERE l.id = ?""",
            (lead_id,),
        ).fetchone()
        return dict(row)


def delete_lead_by_id(lead_id: int) -> bool:
    with get_db_connection() as connection:
        cursor = connection.execute("DELETE FROM leads WHERE id = ?", (lead_id,))
        return cursor.rowcount > 0


def bulk_update_leads(lead_ids: list[int], fields: dict[str, Any]) -> dict[str, int]:
    unique_ids = sorted({int(value) for value in lead_ids})
    if not unique_ids:
        raise ValidationError("Nenhum lead foi selecionado.")
    updated = 0
    not_found = 0
    with get_db_connection() as connection:
        for lead_id in unique_ids:
            exists = connection.execute(
                "SELECT id FROM leads WHERE id = ?", (lead_id,)
            ).fetchone()
            if not exists:
                not_found += 1
                continue
            # Mantém a atualização em uma única transação.
            status = fields.get("status")
            if status:
                if status not in VALID_LEAD_STATUSES:
                    raise ValidationError("Status do lead inválido.")
                previous = connection.execute(
                    "SELECT status FROM leads WHERE id = ?", (lead_id,)
                ).fetchone()["status"]
                connection.execute(
                    "UPDATE leads SET status = ?, updated_at = ? WHERE id = ?",
                    (status, utc_now(), lead_id),
                )
                if previous != status:
                    connection.execute(
                        """INSERT INTO interactions
                        (lead_id, type, content, metadata_json, created_at)
                        VALUES (?, 'status_changed', ?, ?, ?)""",
                        (
                            lead_id,
                            f"Status alterado de {previous} para {status} em lote.",
                            _json({"from": previous, "to": status, "bulk": True}),
                            utc_now(),
                        ),
                    )
                updated += 1
            elif "notes" in fields:
                connection.execute(
                    "UPDATE leads SET notes = ?, updated_at = ? WHERE id = ?",
                    (_text(fields["notes"]), utc_now(), lead_id),
                )
                updated += 1
    return {"requested": len(unique_ids), "updated": updated, "not_found": not_found}


# ---------------------------------------------------------------------------
# Interações, mensagens e jobs
# ---------------------------------------------------------------------------

def create_interaction(
    lead_id: int,
    interaction_type: str,
    content: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not _text(interaction_type):
        raise ValidationError("O tipo de interação é obrigatório.")
    now = utc_now()
    with get_db_connection() as connection:
        exists = connection.execute(
            "SELECT id FROM leads WHERE id = ?", (lead_id,)
        ).fetchone()
        if not exists:
            raise NotFoundError("Lead não encontrado.")
        cursor = connection.execute(
            """INSERT INTO interactions
            (lead_id, type, content, metadata_json, created_at)
            VALUES (?, ?, ?, ?, ?)""",
            (lead_id, interaction_type, content, _json(metadata), now),
        )
        row = connection.execute(
            "SELECT * FROM interactions WHERE id = ?", (cursor.lastrowid,)
        ).fetchone()
        return dict(row)


def list_interactions(lead_id: int) -> list[dict[str, Any]]:
    with get_db_connection() as connection:
        rows = connection.execute(
            "SELECT * FROM interactions WHERE lead_id = ? ORDER BY created_at DESC, id DESC",
            (lead_id,),
        ).fetchall()
        return [dict(row) for row in rows]


def create_scraping_job(
    campaign_id: int,
    niche: str,
    location: str,
    max_results: int,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not _text(niche) or not _text(location):
        raise ValidationError("Nicho e localização são obrigatórios.")
    if int(max_results) < 1:
        raise ValidationError("max_results deve ser maior que zero.")

    now = utc_now()
    with get_db_connection() as connection:
        exists = connection.execute(
            "SELECT id FROM campaigns WHERE id = ?", (campaign_id,)
        ).fetchone()
        if not exists:
            raise NotFoundError("Campanha não encontrada.")
        cursor = connection.execute(
            """INSERT INTO scraping_jobs
            (campaign_id, niche, location, max_results, status, config_json, created_at)
            VALUES (?, ?, ?, ?, 'pending', ?, ?)""",
            (campaign_id, _text(niche), _text(location), int(max_results), _json(config), now),
        )
        row = connection.execute(
            "SELECT * FROM scraping_jobs WHERE id = ?", (cursor.lastrowid,)
        ).fetchone()
        return dict(row)


def get_scraping_job(job_id: int) -> dict[str, Any] | None:
    with get_db_connection() as connection:
        row = connection.execute(
            "SELECT * FROM scraping_jobs WHERE id = ?", (job_id,)
        ).fetchone()
        return _row_dict(row)


def update_scraping_job(job_id: int, fields: dict[str, Any]) -> dict[str, Any] | None:
    allowed = {
        "status", "processed_count", "inserted_count", "duplicate_count",
        "updated_count", "error_count", "with_instagram_count",
        "without_instagram_count", "with_phone_count", "progress_percent",
        "current_step", "error_message", "started_at", "finished_at",
    }
    updates = {key: value for key, value in fields.items() if key in allowed}
    if not updates:
        raise ValidationError("Nenhum campo válido para atualizar o job.")
    if "status" in updates and updates["status"] not in VALID_JOB_STATUSES:
        raise ValidationError("Status do job inválido.")
    if "progress_percent" in updates:
        updates["progress_percent"] = max(0.0, min(100.0, float(updates["progress_percent"])))

    assignments = ", ".join(f"{key} = ?" for key in updates)
    params = list(updates.values()) + [job_id]
    with get_db_connection() as connection:
        cursor = connection.execute(
            f"UPDATE scraping_jobs SET {assignments} WHERE id = ?", params
        )
        if cursor.rowcount == 0:
            return None
        return dict(connection.execute(
            "SELECT * FROM scraping_jobs WHERE id = ?", (job_id,)
        ).fetchone())


def append_scraping_log(
    job_id: int,
    message: str,
    level: str = "INFO",
) -> dict[str, Any]:
    if not _text(message):
        raise ValidationError("A mensagem do log não pode ficar vazia.")
    with get_db_connection() as connection:
        exists = connection.execute(
            "SELECT id FROM scraping_jobs WHERE id = ?", (job_id,)
        ).fetchone()
        if not exists:
            raise NotFoundError("Job de scraping não encontrado.")
        cursor = connection.execute(
            "INSERT INTO scraping_job_logs(job_id, level, message, created_at) VALUES (?, ?, ?, ?)",
            (job_id, _text(level).upper(), _text(message), utc_now()),
        )
        return dict(connection.execute(
            "SELECT * FROM scraping_job_logs WHERE id = ?", (cursor.lastrowid,)
        ).fetchone())


def list_scraping_logs(
    job_id: int,
    after_id: int = 0,
    limit: int = 100,
) -> list[dict[str, Any]]:
    limit = min(max(1, int(limit)), 500)
    with get_db_connection() as connection:
        rows = connection.execute(
            """SELECT * FROM scraping_job_logs
               WHERE job_id = ? AND id > ? ORDER BY id ASC LIMIT ?""",
            (job_id, max(0, int(after_id)), limit),
        ).fetchall()
        return [dict(row) for row in rows]


def get_dashboard_summary(filters: dict[str, Any] | None = None) -> dict[str, Any]:
    filters = filters or {}
    clauses: list[str] = []
    params: list[Any] = []
    campaign_id = _safe_int(filters.get("campaign_id"))
    if campaign_id is not None:
        clauses.append("campaign_id = ?")
        params.append(campaign_id)
    date_from = _text(filters.get("date_from"))
    if date_from:
        clauses.append("substr(created_at, 1, 10) >= ?")
        params.append(date_from)
    date_to = _text(filters.get("date_to"))
    if date_to:
        clauses.append("substr(created_at, 1, 10) <= ?")
        params.append(date_to)
    selected_status = _text(filters.get("status"))
    if selected_status:
        if selected_status not in VALID_LEAD_STATUSES:
            raise ValidationError("Status do lead inválido.")
        clauses.append("status = ?")
        params.append(selected_status)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    with get_db_connection() as connection:
        total = int(connection.execute(
            f"SELECT COUNT(*) FROM leads {where}", params
        ).fetchone()[0])
        status_rows = connection.execute(
            f"SELECT status, COUNT(*) AS count FROM leads {where} GROUP BY status",
            params,
        ).fetchall()
        status_counts = {status: 0 for status in VALID_LEAD_STATUSES}
        status_counts.update({row["status"]: int(row["count"]) for row in status_rows})
        quality = connection.execute(
            f"""SELECT
                SUM(CASE WHEN instagram_handle IS NOT NULL AND instagram_handle <> '' THEN 1 ELSE 0 END) AS with_instagram,
                SUM(CASE WHEN phone_e164 IS NOT NULL AND phone_e164 <> '' THEN 1 ELSE 0 END) AS with_phone
                FROM leads {where}""",
            params,
        ).fetchone()

    with_instagram = int(quality["with_instagram"] or 0)
    with_phone = int(quality["with_phone"] or 0)
    return {
        "summary": {"total_leads": total, **status_counts},
        "quality": {
            "with_instagram": with_instagram,
            "without_instagram": total - with_instagram,
            "with_phone": with_phone,
            "without_phone": total - with_phone,
        },
        "funnel": [
            {"status": status, "count": status_counts[status]}
            for status in (
                "novo", "qualificado", "contatado", "respondeu",
                "reuniao_agendada", "convertido", "perdido",
            )
        ],
    }


# ---------------------------------------------------------------------------
# Adaptadores temporários para o código da v1
# ---------------------------------------------------------------------------

def _legacy_lead_shape(lead: dict[str, Any] | None) -> dict[str, Any] | None:
    if not lead:
        return None
    result = dict(lead)
    result.update({
        "nome_negocio": lead.get("name"),
        "telefone": lead.get("phone_raw"),
        "instagram_handle": (
            f"@{lead['instagram_handle']}" if lead.get("instagram_handle") else ""
        ),
        "nicho_busca": lead.get("category"),
        "endereco_busca": lead.get("address"),
        "campaign": lead.get("campaign_name"),
        "status_funil": lead.get("status"),
        "data_raspagem": lead.get("scraped_at") or lead.get("created_at"),
        "data_contato": lead.get("contacted_at"),
        "data_contato_1": lead.get("first_contacted_at"),
        "data_contato_2": lead.get("follow_up_at"),
    })
    return result


def salvar_lead(
    lead_data: dict[str, Any],
    campaign_name: str,
    nicho_busca: str,
    endereco_busca: str,
) -> int | None:
    """Adaptador legado; não exige telefone e não duplica dentro da campanha."""
    try:
        result = create_lead({
            **lead_data,
            "campaign": campaign_name,
            "category": nicho_busca,
            "address": endereco_busca,
            "source": "google_maps",
        })
        return int(result["id"])
    except (ValidationError, NotFoundError, ConflictError, sqlite3.Error) as exc:
        logger.error("Erro ao salvar lead legado: %s", exc)
        return None


def get_lead_by_id(lead_id: int) -> dict[str, Any] | None:
    return _legacy_lead_shape(get_lead(lead_id))


def get_lead_by_telefone(telefone: str) -> dict[str, Any] | None:
    normalized = normalize_phone(telefone)
    with get_db_connection() as connection:
        row = connection.execute(
            """SELECT l.*, c.name AS campaign_name
               FROM leads l JOIN campaigns c ON c.id = l.campaign_id
               WHERE l.phone_e164 = ? OR l.phone_raw = ?
               ORDER BY l.id LIMIT 1""",
            (normalized, _text(telefone)),
        ).fetchone()
        return _legacy_lead_shape(_row_dict(row))


def get_leads_by_campaign(campaign: str) -> list[dict[str, Any]]:
    with get_db_connection() as connection:
        campaign_id = _safe_int(campaign)
        if campaign_id is not None:
            rows = connection.execute(
                """SELECT l.*, c.name AS campaign_name
                   FROM leads l JOIN campaigns c ON c.id = l.campaign_id
                   WHERE l.campaign_id = ?
                   ORDER BY l.created_at DESC, l.id DESC""",
                (campaign_id,),
            ).fetchall()
        else:
            rows = connection.execute(
                """SELECT l.*, c.name AS campaign_name
                   FROM leads l JOIN campaigns c ON c.id = l.campaign_id
                   WHERE c.name = ? COLLATE NOCASE
                   ORDER BY l.created_at DESC, l.id DESC""",
                (_text(campaign),),
            ).fetchall()
        return [_legacy_lead_shape(dict(row)) for row in rows]


def get_unique_campaigns() -> list[str]:
    return [campaign["name"] for campaign in list_campaigns()]


def get_status_counts(campaign: str) -> list[dict[str, Any]]:
    campaign_id = _safe_int(campaign)
    with get_db_connection() as connection:
        if campaign_id is not None:
            rows = connection.execute(
                """SELECT status, COUNT(*) AS count FROM leads
                   WHERE campaign_id = ? GROUP BY status""",
                (campaign_id,),
            ).fetchall()
        else:
            rows = connection.execute(
                """SELECT l.status, COUNT(*) AS count
                   FROM leads l JOIN campaigns c ON c.id = l.campaign_id
                   WHERE c.name = ? COLLATE NOCASE GROUP BY l.status""",
                (_text(campaign),),
            ).fetchall()
    return [
        {"status_funil": row["status"], "count": int(row["count"])}
        for row in rows
    ]


def delete_lead(lead_id: int) -> bool:
    return delete_lead_by_id(lead_id)


def update_lead(
    lead_id: int,
    status: str | None = None,
    instagram_handle: str | None = None,
) -> bool:
    """Adaptador temporário para as assinaturas usadas no app.py legado."""
    updates: dict[str, Any] = {}
    if status:
        if status == "contatado_2":
            updates["status"] = "contatado"
            current = get_lead(lead_id)
            if not current:
                return False
            now = utc_now()
            with get_db_connection() as connection:
                connection.execute(
                    "UPDATE leads SET follow_up_at = ?, updated_at = ? WHERE id = ?",
                    (now, now, lead_id),
                )
                connection.execute(
                    "INSERT INTO interactions(lead_id, type, content, metadata_json, created_at) "
                    "VALUES (?, 'legacy_follow_up', ?, ?, ?)",
                    (lead_id, "Follow-up registrado pelo adaptador legado.", _json({}), now),
                )
        elif status == "descartado":
            updates["status"] = "perdido"
        else:
            updates["status"] = status
            if status == "contatado":
                now = utc_now()
                with get_db_connection() as connection:
                    connection.execute(
                        "UPDATE leads SET contacted_at = COALESCE(contacted_at, ?), "
                        "first_contacted_at = COALESCE(first_contacted_at, ?), "
                        "updated_at = ? WHERE id = ?",
                        (now, now, now, lead_id),
                    )
    if instagram_handle is not None:
        updates["instagram_handle"] = instagram_handle
    if not updates:
        return False
    try:
        return update_lead_fields(lead_id, updates) is not None
    except (ValidationError, ConflictError):
        return False


if __name__ == "__main__":
    migration_report = init_db()
    logger.info("Inicialização concluída: %s", migration_report)

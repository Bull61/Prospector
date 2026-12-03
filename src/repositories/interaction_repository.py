"""Repositório de interações e histórico comercial do ProspectorLocal v2.

As interações representam eventos imutáveis associados a um lead: notas,
mensagens geradas/editadas, abertura do WhatsApp, confirmação de contato,
respostas, reuniões e alterações de status.

Este módulo é responsável somente pela persistência. Não altera o status do
lead como efeito colateral de registrar um evento. Em especial,
``whatsapp_opened`` não significa que a mensagem foi enviada.

Uso:
    repository = InteractionRepository()
    event = repository.create(
        lead_id=42,
        interaction_type="contact_confirmed",
        content="Primeiro contato realizado.",
    )
    history = repository.list_for_lead(42)

O banco deve ser inicializado previamente por ``src.database.init_db()``.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

try:
    from src.database import (
        NotFoundError,
        ValidationError,
        get_db_connection,
        utc_now,
    )
except ImportError:  # Compatibilidade quando src/ estiver no PYTHONPATH.
    from database import (  # type: ignore
        NotFoundError,
        ValidationError,
        get_db_connection,
        utc_now,
    )


# Inclui eventos legados usados pela migração da v1. Não remova os dois tipos
# legados enquanto houver registros importados com esses identificadores.
ALLOWED_INTERACTION_TYPES = {
    "note",
    "message_generated",
    "message_edited",
    "whatsapp_opened",
    "contact_confirmed",
    "response_received",
    "meeting_scheduled",
    "status_changed",
    "legacy_contact",
    "legacy_follow_up",
}

MAX_CONTENT_LENGTH = 10_000
MAX_METADATA_BYTES = 32_000
MAX_PER_PAGE = 200
DEFAULT_PER_PAGE = 50


class InteractionRepository:
    """Acesso ao histórico comercial persistido em ``interactions``.

    Args:
        db_path: banco SQLite opcional. Útil para testes e ambientes isolados.
                 Quando omitido, utiliza ``V2_DB_PATH`` via ``get_db_connection``.

    Observação:
        O histórico é append-only por desenho. A correção de um evento deve
        ser registrada como uma nova interação, evitando apagar a trilha de
        auditoria de uma oportunidade comercial.
    """

    def __init__(self, db_path: Optional[str | Path] = None) -> None:
        self.db_path = Path(db_path).expanduser() if db_path else None

    def _connect(self):
        return get_db_connection(self.db_path)

    # ------------------------------------------------------------------
    # Validação e serialização
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_id(value: Any, field: str) -> int:
        if isinstance(value, bool):
            raise ValidationError(f"Identificador '{field}' inválido.")
        try:
            parsed = int(value)
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                f"Identificador '{field}' deve ser um número inteiro."
            ) from exc
        if parsed <= 0:
            raise ValidationError(
                f"Identificador '{field}' deve ser maior que zero."
            )
        return parsed

    @staticmethod
    def _validate_page(page: Any, per_page: Any) -> tuple[int, int]:
        if isinstance(page, bool) or isinstance(per_page, bool):
            raise ValidationError("Paginação inválida.")
        try:
            parsed_page = int(page)
            parsed_per_page = int(per_page)
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                "Página e quantidade por página devem ser números inteiros."
            ) from exc

        if parsed_page < 1:
            raise ValidationError("A página deve ser maior ou igual a 1.")
        if not 1 <= parsed_per_page <= MAX_PER_PAGE:
            raise ValidationError(
                f"per_page deve estar entre 1 e {MAX_PER_PAGE}."
            )
        return parsed_page, parsed_per_page

    @staticmethod
    def _clean_content(value: Any) -> Optional[str]:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValidationError("O conteúdo da interação deve ser textual.")
        cleaned = value.strip()
        if len(cleaned) > MAX_CONTENT_LENGTH:
            raise ValidationError(
                f"O conteúdo não pode exceder {MAX_CONTENT_LENGTH} caracteres."
            )
        return cleaned or None

    @staticmethod
    def _serialize_metadata(metadata: Optional[Mapping[str, Any]]) -> str:
        if metadata is None:
            metadata = {}
        if not isinstance(metadata, Mapping):
            raise ValidationError("metadata deve ser um objeto JSON.")
        try:
            serialized = json.dumps(
                dict(metadata),
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            )
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                "metadata contém valores que não podem ser serializados em JSON."
            ) from exc

        if len(serialized.encode("utf-8")) > MAX_METADATA_BYTES:
            raise ValidationError(
                f"metadata não pode exceder {MAX_METADATA_BYTES} bytes."
            )
        return serialized

    @staticmethod
    def _validate_type(interaction_type: Any) -> str:
        if not isinstance(interaction_type, str):
            raise ValidationError("O tipo da interação deve ser textual.")
        normalized = interaction_type.strip().lower()
        if normalized not in ALLOWED_INTERACTION_TYPES:
            allowed = ", ".join(sorted(ALLOWED_INTERACTION_TYPES))
            raise ValidationError(
                f"Tipo de interação inválido. Tipos permitidos: {allowed}."
            )
        return normalized

    @staticmethod
    def _validate_date(value: Any, field: str) -> Optional[str]:
        if value in (None, ""):
            return None
        if not isinstance(value, str):
            raise ValidationError(f"{field} deve estar no formato YYYY-MM-DD.")
        try:
            parsed = date.fromisoformat(value)
        except ValueError as exc:
            raise ValidationError(
                f"{field} deve estar no formato YYYY-MM-DD."
            ) from exc
        if parsed.isoformat() != value:
            raise ValidationError(f"{field} deve estar no formato YYYY-MM-DD.")
        return value

    @staticmethod
    def _decode_row(row: Optional[sqlite3.Row]) -> Optional[dict[str, Any]]:
        if row is None:
            return None
        result = dict(row)
        raw_metadata = result.get("metadata_json") or "{}"
        try:
            decoded = json.loads(raw_metadata)
            result["metadata"] = decoded if isinstance(decoded, dict) else {}
        except (TypeError, json.JSONDecodeError):
            # Não torna um histórico antigo ilegível se houver JSON malformado.
            result["metadata"] = {}
            result["metadata_invalid"] = True
        return result

    @staticmethod
    def _pagination(total: int, page: int, per_page: int) -> dict[str, Any]:
        pages = (total + per_page - 1) // per_page
        return {
            "page": page,
            "per_page": per_page,
            "total": total,
            "pages": pages,
            "has_next": page < pages,
            "has_prev": page > 1 and total > 0,
        }

    # ------------------------------------------------------------------
    # Escrita
    # ------------------------------------------------------------------

    def create(
        self,
        lead_id: int,
        interaction_type: str,
        content: Optional[str] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        *,
        occurred_at: Optional[str] = None,
    ) -> dict[str, Any]:
        """Registra um evento para um lead existente.

        ``occurred_at`` é reservado principalmente para importação de eventos
        legados. Na operação normal, o timestamp é gerado pelo servidor em UTC.
        Esta função nunca altera o status do lead.
        """
        parsed_lead_id = self._validate_id(lead_id, "lead_id")
        parsed_type = self._validate_type(interaction_type)
        parsed_content = self._clean_content(content)
        metadata_json = self._serialize_metadata(metadata)

        timestamp = utc_now()
        if occurred_at is not None:
            if not isinstance(occurred_at, str) or not occurred_at.strip():
                raise ValidationError("occurred_at deve ser uma data ISO 8601.")
            candidate = occurred_at.strip()
            try:
                # Aceita timestamps ISO 8601 com Z ou offset explícito.
                parsed_datetime = datetime.fromisoformat(
                    candidate.replace("Z", "+00:00")
                )
            except ValueError as exc:
                raise ValidationError(
                    "occurred_at deve estar no formato ISO 8601."
                ) from exc
            if parsed_datetime.tzinfo is None:
                raise ValidationError(
                    "occurred_at deve incluir fuso horário."
                )
            timestamp = candidate

        with self._connect() as connection:
            lead = connection.execute(
                "SELECT id FROM leads WHERE id = ?",
                (parsed_lead_id,),
            ).fetchone()
            if lead is None:
                raise NotFoundError("Lead não encontrado.")

            cursor = connection.execute(
                """INSERT INTO interactions
                   (lead_id, type, content, metadata_json, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (
                    parsed_lead_id,
                    parsed_type,
                    parsed_content,
                    metadata_json,
                    timestamp,
                ),
            )
            row = connection.execute(
                "SELECT * FROM interactions WHERE id = ?",
                (cursor.lastrowid,),
            ).fetchone()

        result = self._decode_row(row)
        assert result is not None
        return result

    def record_status_change(
        self,
        lead_id: int,
        old_status: str,
        new_status: str,
        *,
        metadata: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        """Registra a transição de status sem executar a própria transição."""
        if not isinstance(old_status, str) or not old_status.strip():
            raise ValidationError("old_status é obrigatório.")
        if not isinstance(new_status, str) or not new_status.strip():
            raise ValidationError("new_status é obrigatório.")

        event_metadata = dict(metadata or {})
        event_metadata.update({
            "old_status": old_status.strip(),
            "new_status": new_status.strip(),
        })
        return self.create(
            lead_id=lead_id,
            interaction_type="status_changed",
            content=f"Status alterado de '{old_status}' para '{new_status}'.",
            metadata=event_metadata,
        )

    # ------------------------------------------------------------------
    # Leitura individual e por lead
    # ------------------------------------------------------------------

    def get_by_id(self, interaction_id: int) -> Optional[dict[str, Any]]:
        parsed_id = self._validate_id(interaction_id, "interaction_id")
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM interactions WHERE id = ?",
                (parsed_id,),
            ).fetchone()
        return self._decode_row(row)

    def list_for_lead(
        self,
        lead_id: int,
        *,
        interaction_type: Optional[str] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        search: Optional[str] = None,
        page: int = 1,
        per_page: int = DEFAULT_PER_PAGE,
        order: str = "desc",
    ) -> dict[str, Any]:
        """Lista eventos de um lead, com filtros e paginação."""
        parsed_lead_id = self._validate_id(lead_id, "lead_id")
        parsed_page, parsed_per_page = self._validate_page(page, per_page)
        parsed_type = (
            self._validate_type(interaction_type)
            if interaction_type not in (None, "")
            else None
        )
        start_date = self._validate_date(date_from, "date_from")
        end_date = self._validate_date(date_to, "date_to")
        if start_date and end_date and start_date > end_date:
            raise ValidationError("date_from não pode ser posterior a date_to.")
        if order.lower() not in {"asc", "desc"}:
            raise ValidationError("order deve ser 'asc' ou 'desc'.")

        clauses = ["lead_id = ?"]
        params: list[Any] = [parsed_lead_id]
        if parsed_type:
            clauses.append("type = ?")
            params.append(parsed_type)
        if start_date:
            clauses.append("substr(created_at, 1, 10) >= ?")
            params.append(start_date)
        if end_date:
            clauses.append("substr(created_at, 1, 10) <= ?")
            params.append(end_date)
        if search:
            if not isinstance(search, str):
                raise ValidationError("search deve ser textual.")
            term = search.strip()
            if term:
                escaped = term.replace("!", "!!").replace("%", "!%").replace("_", "!_")
                clauses.append("COALESCE(content, '') LIKE ? ESCAPE '!' COLLATE NOCASE")
                params.append(f"%{escaped}%")

        where_sql = "WHERE " + " AND ".join(clauses)
        offset = (parsed_page - 1) * parsed_per_page

        with self._connect() as connection:
            exists = connection.execute(
                "SELECT id FROM leads WHERE id = ?",
                (parsed_lead_id,),
            ).fetchone()
            if exists is None:
                raise NotFoundError("Lead não encontrado.")

            total = int(connection.execute(
                f"SELECT COUNT(*) FROM interactions {where_sql}",
                params,
            ).fetchone()[0])
            rows = connection.execute(
                f"""SELECT * FROM interactions {where_sql}
                    ORDER BY created_at {order.upper()}, id {order.upper()}
                    LIMIT ? OFFSET ?""",
                [*params, parsed_per_page, offset],
            ).fetchall()

        return {
            "items": [self._decode_row(row) for row in rows],
            "pagination": self._pagination(total, parsed_page, parsed_per_page),
        }

    # ------------------------------------------------------------------
    # Consulta transversal do histórico
    # ------------------------------------------------------------------

    def list(
        self,
        *,
        lead_id: Optional[int] = None,
        campaign_id: Optional[int] = None,
        interaction_type: Optional[str] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        search: Optional[str] = None,
        page: int = 1,
        per_page: int = DEFAULT_PER_PAGE,
        order: str = "desc",
    ) -> dict[str, Any]:
        """Lista interações de toda a base com filtros opcionais.

        Os resultados incluem ``lead_name`` e ``campaign_id`` para a interface
        de histórico geral. A consulta não inclui dados privados adicionais.
        """
        parsed_page, parsed_per_page = self._validate_page(page, per_page)
        parsed_lead_id = (
            self._validate_id(lead_id, "lead_id") if lead_id is not None else None
        )
        parsed_campaign_id = (
            self._validate_id(campaign_id, "campaign_id")
            if campaign_id is not None else None
        )
        parsed_type = (
            self._validate_type(interaction_type)
            if interaction_type not in (None, "")
            else None
        )
        start_date = self._validate_date(date_from, "date_from")
        end_date = self._validate_date(date_to, "date_to")
        if start_date and end_date and start_date > end_date:
            raise ValidationError("date_from não pode ser posterior a date_to.")
        if order.lower() not in {"asc", "desc"}:
            raise ValidationError("order deve ser 'asc' ou 'desc'.")

        clauses: list[str] = []
        params: list[Any] = []
        if parsed_lead_id is not None:
            clauses.append("i.lead_id = ?")
            params.append(parsed_lead_id)
        if parsed_campaign_id is not None:
            clauses.append("l.campaign_id = ?")
            params.append(parsed_campaign_id)
        if parsed_type:
            clauses.append("i.type = ?")
            params.append(parsed_type)
        if start_date:
            clauses.append("substr(i.created_at, 1, 10) >= ?")
            params.append(start_date)
        if end_date:
            clauses.append("substr(i.created_at, 1, 10) <= ?")
            params.append(end_date)
        if search:
            if not isinstance(search, str):
                raise ValidationError("search deve ser textual.")
            term = search.strip()
            if term:
                escaped = term.replace("!", "!!").replace("%", "!%").replace("_", "!_")
                clauses.append(
                    "(COALESCE(i.content, '') LIKE ? ESCAPE '!' COLLATE NOCASE "
                    "OR l.name LIKE ? ESCAPE '!' COLLATE NOCASE)"
                )
                params.extend([f"%{escaped}%", f"%{escaped}%"])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        offset = (parsed_page - 1) * parsed_per_page

        with self._connect() as connection:
            if parsed_lead_id is not None and connection.execute(
                "SELECT id FROM leads WHERE id = ?", (parsed_lead_id,)
            ).fetchone() is None:
                raise NotFoundError("Lead não encontrado.")
            if parsed_campaign_id is not None and connection.execute(
                "SELECT id FROM campaigns WHERE id = ?", (parsed_campaign_id,)
            ).fetchone() is None:
                raise NotFoundError("Campanha não encontrada.")

            total = int(connection.execute(
                f"""SELECT COUNT(*)
                    FROM interactions i
                    JOIN leads l ON l.id = i.lead_id
                    {where_sql}""",
                params,
            ).fetchone()[0])
            rows = connection.execute(
                f"""SELECT i.*, l.name AS lead_name,
                           l.campaign_id, c.name AS campaign_name
                    FROM interactions i
                    JOIN leads l ON l.id = i.lead_id
                    JOIN campaigns c ON c.id = l.campaign_id
                    {where_sql}
                    ORDER BY i.created_at {order.upper()}, i.id {order.upper()}
                    LIMIT ? OFFSET ?""",
                [*params, parsed_per_page, offset],
            ).fetchall()

        return {
            "items": [self._decode_row(row) for row in rows],
            "pagination": self._pagination(total, parsed_page, parsed_per_page),
        }

    # ------------------------------------------------------------------
    # Indicadores
    # ------------------------------------------------------------------

    def count_by_type(
        self,
        *,
        lead_id: Optional[int] = None,
        campaign_id: Optional[int] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
    ) -> dict[str, int]:
        """Retorna a quantidade de eventos agrupada por tipo."""
        parsed_lead_id = (
            self._validate_id(lead_id, "lead_id") if lead_id is not None else None
        )
        parsed_campaign_id = (
            self._validate_id(campaign_id, "campaign_id")
            if campaign_id is not None else None
        )
        start_date = self._validate_date(date_from, "date_from")
        end_date = self._validate_date(date_to, "date_to")
        if start_date and end_date and start_date > end_date:
            raise ValidationError("date_from não pode ser posterior a date_to.")

        clauses: list[str] = []
        params: list[Any] = []
        join_leads = parsed_campaign_id is not None
        if parsed_lead_id is not None:
            clauses.append("i.lead_id = ?")
            params.append(parsed_lead_id)
        if parsed_campaign_id is not None:
            clauses.append("l.campaign_id = ?")
            params.append(parsed_campaign_id)
        if start_date:
            clauses.append("substr(i.created_at, 1, 10) >= ?")
            params.append(start_date)
        if end_date:
            clauses.append("substr(i.created_at, 1, 10) <= ?")
            params.append(end_date)

        join_sql = "JOIN leads l ON l.id = i.lead_id" if join_leads else ""
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        query = (
            "SELECT i.type, COUNT(*) AS amount FROM interactions i "
            f"{join_sql} {where_sql} GROUP BY i.type"
        )
        with self._connect() as connection:
            rows = connection.execute(query, params).fetchall()
        return {row["type"]: int(row["amount"]) for row in rows}

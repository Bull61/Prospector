"""Repositório SQLite para leads do ProspectorLocal v2.

Este módulo concentra a persistência e as consultas de leads. Ele não contém
lógica de Flask, renderização HTML, Playwright ou chamadas ao Gemini.

Exemplo:
    repository = LeadRepository()
    result = repository.create({"campaign_id": 1, "name": "Clínica Exemplo"})
    page = repository.list(campaign_id=1, status="novo")

O repositório usa o esquema definido em ``src.database`` e aceita ``db_path``
para facilitar testes com bancos temporários.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Mapping, Optional

try:
    from src.database import (
        VALID_LEAD_STATUSES,
        ConflictError,
        NotFoundError,
        ValidationError,
        get_db_connection,
        utc_now,
    )
    from src.validators.normalization import (
        clean_text,
        comparison_key,
        make_dedupe_key,
        normalize_address,
        normalize_google_maps_url,
        normalize_instagram,
        normalize_name,
        normalize_phone,
        normalize_website,
    )
except ImportError:  # Compatibilidade quando src/ estiver no sys.path.
    from database import (  # type: ignore
        VALID_LEAD_STATUSES,
        ConflictError,
        NotFoundError,
        ValidationError,
        get_db_connection,
        utc_now,
    )
    from validators.normalization import (  # type: ignore
        clean_text,
        comparison_key,
        make_dedupe_key,
        normalize_address,
        normalize_google_maps_url,
        normalize_instagram,
        normalize_name,
        normalize_phone,
        normalize_website,
    )


_ALLOWED_CREATE_FIELDS = {
    "campaign_id", "campaign", "campaign_name",
    "name", "nome_negocio", "category", "nicho_busca",
    "address", "endereco_busca", "phone_raw", "phone",
    "telefone", "phone_e164", "instagram_url", "instagram_handle",
    "instagram", "website_url", "google_place_id", "google_maps_url",
    "status", "status_funil", "notes", "source",
}

_ALLOWED_UPDATE_FIELDS = {
    "name", "category", "address", "phone_raw", "phone",
    "phone_e164", "instagram_url", "instagram_handle", "website_url",
    "google_place_id", "google_maps_url", "status", "notes",
    "follow_up_at",
}

_ALLOWED_SORT_FIELDS = {
    "id": "l.id",
    "name": "l.name COLLATE NOCASE",
    "category": "l.category COLLATE NOCASE",
    "address": "l.address COLLATE NOCASE",
    "status": "l.status",
    "created_at": "l.created_at",
    "updated_at": "l.updated_at",
    "phone_e164": "l.phone_e164",
    "campaign_name": "c.name COLLATE NOCASE",
}

_MAX_PER_PAGE = 200
_MAX_BULK_SIZE = 500


class LeadRepository:
    """Acesso de persistência à tabela ``leads``.

    Args:
        db_path: caminho opcional para um banco SQLite. Quando omitido, usa
            ``V2_DB_PATH`` por meio de ``get_db_connection``.
    """

    def __init__(self, db_path: Optional[str | Path] = None) -> None:
        self.db_path = Path(db_path).expanduser() if db_path else None

    def _connect(self):
        return get_db_connection(self.db_path)

    # ------------------------------------------------------------------
    # Validação e normalização
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_id(value: Any, field: str = "lead_id") -> int:
        if isinstance(value, bool):
            raise ValidationError(f"Identificador '{field}' inválido.")
        try:
            parsed = int(value)
        except (TypeError, ValueError) as exc:
            raise ValidationError(f"Identificador '{field}' inválido.") from exc
        if parsed <= 0:
            raise ValidationError(f"Identificador '{field}' deve ser positivo.")
        return parsed

    @staticmethod
    def _validate_page(page: Any, per_page: Any) -> tuple[int, int]:
        if isinstance(page, bool) or not isinstance(page, int) or page < 1:
            raise ValidationError("page deve ser um inteiro maior que zero.")
        if (
            isinstance(per_page, bool)
            or not isinstance(per_page, int)
            or not 1 <= per_page <= _MAX_PER_PAGE
        ):
            raise ValidationError(
                f"per_page deve ser um inteiro entre 1 e {_MAX_PER_PAGE}."
            )
        return page, per_page

    @staticmethod
    def _text(value: Any, field: str, *, nullable: bool = False,
              max_length: int = 2000) -> Optional[str]:
        if value is None:
            if nullable:
                return None
            return ""
        if isinstance(value, (dict, list, tuple, set, bool)):
            raise ValidationError(f"O campo '{field}' deve ser textual.")
        cleaned = clean_text(value, max_length=max_length)
        if not cleaned and not nullable:
            return ""
        return cleaned

    @staticmethod
    def _first(data: Mapping[str, Any], *keys: str) -> Any:
        for key in keys:
            if key in data and data[key] is not None:
                return data[key]
        return None

    def _normalize_payload(self, data: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(data, Mapping):
            raise ValidationError("Os dados do lead devem ser um objeto.")

        unknown = set(data.keys()) - _ALLOWED_CREATE_FIELDS
        if unknown:
            # Não rejeitar metadados extras silenciosamente: erro claro evita
            # que o frontend acredite ter persistido campos não suportados.
            names = ", ".join(sorted(str(item) for item in unknown))
            raise ValidationError(f"Campos não permitidos: {names}.")

        name = normalize_name(self._first(data, "name", "nome_negocio"))
        if not name:
            raise ValidationError("O nome do estabelecimento é obrigatório.")

        raw_phone = self._first(data, "phone_raw", "phone", "telefone")
        if raw_phone is None:
            raw_phone = data.get("phone_e164")
        phone_raw = self._text(
            raw_phone, "phone_raw", nullable=True, max_length=80
        )
        phone_e164 = normalize_phone(phone_raw) if phone_raw else None

        instagram_input = self._first(
            data, "instagram_url", "instagram_handle", "instagram"
        )
        instagram_url, instagram_handle = normalize_instagram(instagram_input)

        status = self._first(data, "status", "status_funil") or "novo"
        if status not in VALID_LEAD_STATUSES:
            raise ValidationError("Status do lead inválido.")

        place_id = self._text(
            data.get("google_place_id"), "google_place_id",
            nullable=True, max_length=300,
        )
        category = self._text(
            self._first(data, "category", "nicho_busca"), "category",
            nullable=True, max_length=200,
        )
        address = normalize_address(
            self._first(data, "address", "endereco_busca")
        )
        website = normalize_website(data.get("website_url"))
        maps_url = normalize_google_maps_url(data.get("google_maps_url"))
        notes = self._text(
            data.get("notes"), "notes", nullable=True, max_length=10000
        )
        source = self._text(
            data.get("source", "manual"), "source",
            max_length=50,
        ) or "manual"

        campaign_id = data.get("campaign_id")
        if campaign_id is not None:
            campaign_id = self._validate_id(campaign_id, "campaign_id")

        return {
            "campaign_id": campaign_id,
            "campaign_name": self._text(
                self._first(data, "campaign", "campaign_name"),
                "campaign_name", nullable=True, max_length=200,
            ),
            "name": name,
            "category": category,
            "address": address,
            "phone_raw": phone_raw,
            "phone_e164": phone_e164,
            "instagram_url": instagram_url,
            "instagram_handle": instagram_handle,
            "website_url": website,
            "google_place_id": place_id,
            "google_maps_url": maps_url,
            "status": status,
            "notes": notes,
            "source": source,
        }

    @staticmethod
    def _dedupe_key(lead: Mapping[str, Any]) -> str:
        return make_dedupe_key(
            google_place_id=lead.get("google_place_id"),
            phone_e164=lead.get("phone_e164"),
            instagram_handle=lead.get("instagram_handle"),
            name=lead.get("name"),
            address=lead.get("address"),
        )

    @staticmethod
    def _fetch_with_campaign(connection: sqlite3.Connection,
                             lead_id: int) -> Optional[dict[str, Any]]:
        row = connection.execute(
            """SELECT l.*, c.name AS campaign_name,
                      c.niche AS campaign_niche,
                      c.location AS campaign_location
               FROM leads l
               JOIN campaigns c ON c.id = l.campaign_id
               WHERE l.id = ?""",
            (lead_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    def _find_duplicate(
        self,
        connection: sqlite3.Connection,
        campaign_id: int,
        lead: Mapping[str, Any],
        dedupe_key: str,
        *,
        exclude_id: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        """Localiza correspondência forte ou fallback conservador na campanha."""
        identity_checks = (
            ("google_place_id", lead.get("google_place_id")),
            ("phone_e164", lead.get("phone_e164")),
            ("instagram_handle", lead.get("instagram_handle")),
        )
        for column, value in identity_checks:
            if not value:
                continue
            sql = (
                f"SELECT * FROM leads WHERE campaign_id = ? AND {column} = ?"
            )
            params: list[Any] = [campaign_id, value]
            if exclude_id is not None:
                sql += " AND id <> ?"
                params.append(exclude_id)
            row = connection.execute(sql + " ORDER BY id LIMIT 1", params).fetchone()
            if row is not None:
                return dict(row)

        sql = "SELECT * FROM leads WHERE campaign_id = ? AND dedupe_key = ?"
        params = [campaign_id, dedupe_key]
        if exclude_id is not None:
            sql += " AND id <> ?"
            params.append(exclude_id)
        row = connection.execute(sql + " ORDER BY id LIMIT 1", params).fetchone()
        if row is not None:
            return dict(row)

        # Fallback: somente combina nome e endereço quando ambos estão
        # presentes. Sem endereço, o nome isolado é fraco para mesclagem.
        target_name = comparison_key(lead.get("name"))
        target_address = comparison_key(lead.get("address"))
        if target_name and target_address:
            sql = """SELECT * FROM leads
                     WHERE campaign_id = ? AND id <> COALESCE(?, -1)
                     AND name IS NOT NULL"""
            rows = connection.execute(sql, (campaign_id, exclude_id)).fetchall()
            for row in rows:
                if (
                    comparison_key(row["name"]) == target_name
                    and comparison_key(row["address"]) == target_address
                ):
                    return dict(row)
        return None

    @staticmethod
    def _enrich_missing_fields(
        connection: sqlite3.Connection,
        existing: Mapping[str, Any],
        candidate: Mapping[str, Any],
    ) -> bool:
        """Preenche somente campos vazios; nunca sobrescreve dados existentes."""
        fillable = (
            "category", "address", "phone_raw", "phone_e164",
            "instagram_url", "instagram_handle", "website_url",
            "google_place_id", "google_maps_url",
        )
        updates: dict[str, Any] = {}
        for field in fillable:
            old_value = existing.get(field)
            new_value = candidate.get(field)
            if (old_value is None or str(old_value).strip() == "") and new_value:
                updates[field] = new_value

        if not updates:
            return False

        merged = dict(existing)
        merged.update(updates)
        updates["dedupe_key"] = LeadRepository._dedupe_key(merged)
        updates["updated_at"] = utc_now()
        assignments = ", ".join(f"{field} = ?" for field in updates)
        try:
            connection.execute(
                f"UPDATE leads SET {assignments} WHERE id = ?",
                [*updates.values(), existing["id"]],
            )
        except sqlite3.IntegrityError:
            # Uma chave de deduplicação mais forte pode colidir com outro lead.
            # Os demais campos enriquecidos são persistidos sem trocar a chave.
            updates.pop("dedupe_key", None)
            if not updates:
                return False
            assignments = ", ".join(f"{field} = ?" for field in updates)
            connection.execute(
                f"UPDATE leads SET {assignments} WHERE id = ?",
                [*updates.values(), existing["id"]],
            )
        return True

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------

    def create(self, data: Mapping[str, Any]) -> dict[str, Any]:
        """Cria lead ou enriquece um duplicado identificado na mesma campanha.

        Retorna o lead persistido acrescido de ``created``, ``duplicate`` e
        ``enriched`` para que a camada de serviço possa montar o resumo.
        """
        lead = self._normalize_payload(data)
        dedupe_key = self._dedupe_key(lead)
        now = utc_now()

        with self._connect() as connection:
            campaign_id = lead.get("campaign_id")
            if campaign_id is None:
                campaign_name = lead.get("campaign_name")
                if not campaign_name:
                    raise ValidationError("campaign_id é obrigatório.")
                campaign_row = connection.execute(
                    "SELECT id FROM campaigns WHERE name = ? COLLATE NOCASE "
                    "ORDER BY id LIMIT 1",
                    (campaign_name,),
                ).fetchone()
                if campaign_row is None:
                    raise NotFoundError("Campanha não encontrada.")
                campaign_id = int(campaign_row["id"])

            campaign = connection.execute(
                "SELECT id FROM campaigns WHERE id = ?", (campaign_id,)
            ).fetchone()
            if campaign is None:
                raise NotFoundError("Campanha não encontrada.")

            duplicate = self._find_duplicate(
                connection, campaign_id, lead, dedupe_key
            )
            if duplicate:
                enriched = self._enrich_missing_fields(
                    connection, duplicate, lead
                )
                result = self._fetch_with_campaign(
                    connection, int(duplicate["id"])
                )
                assert result is not None
                result.update({
                    "created": False,
                    "duplicate": True,
                    "enriched": enriched,
                })
                return result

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
                        campaign_id, lead["name"], lead["category"],
                        lead["address"], lead["phone_raw"], lead["phone_e164"],
                        lead["instagram_url"], lead["instagram_handle"],
                        lead["website_url"], lead["google_place_id"],
                        lead["google_maps_url"], lead["status"], lead["notes"],
                        dedupe_key, lead["source"],
                        now if lead["source"] == "google_maps" else None,
                        now, now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                # Proteção final contra duas inserções concorrentes.
                duplicate = self._find_duplicate(
                    connection, campaign_id, lead, dedupe_key
                )
                if duplicate:
                    result = self._fetch_with_campaign(
                        connection, int(duplicate["id"])
                    )
                    assert result is not None
                    result.update({
                        "created": False,
                        "duplicate": True,
                        "enriched": False,
                    })
                    return result
                raise ConflictError(
                    "Não foi possível inserir o lead por conflito de unicidade."
                ) from exc

            result = self._fetch_with_campaign(connection, int(cursor.lastrowid))
            assert result is not None
            result.update({
                "created": True,
                "duplicate": False,
                "enriched": False,
            })
            return result

    def get_by_id(self, lead_id: int) -> Optional[dict[str, Any]]:
        parsed_id = self._validate_id(lead_id)
        with self._connect() as connection:
            return self._fetch_with_campaign(connection, parsed_id)

    def get_by_phone(
        self,
        phone: str,
        *,
        campaign_id: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        normalized = normalize_phone(phone)
        if not normalized:
            raise ValidationError("Telefone inválido ou incompleto.")
        clauses = ["l.phone_e164 = ?"]
        params: list[Any] = [normalized]
        if campaign_id is not None:
            clauses.append("l.campaign_id = ?")
            params.append(self._validate_id(campaign_id, "campaign_id"))
        with self._connect() as connection:
            row = connection.execute(
                """SELECT l.*, c.name AS campaign_name,
                          c.niche AS campaign_niche,
                          c.location AS campaign_location
                   FROM leads l JOIN campaigns c ON c.id = l.campaign_id
                   WHERE """ + " AND ".join(clauses) + " ORDER BY l.id LIMIT 1",
                params,
            ).fetchone()
            return dict(row) if row is not None else None

    def list(
        self,
        *,
        filters: Optional[Mapping[str, Any]] = None,
        campaign_id: Optional[int] = None,
        status: Optional[str] = None,
        search: Optional[str] = None,
        niche: Optional[str] = None,
        location: Optional[str] = None,
        has_instagram: Optional[bool] = None,
        has_phone: Optional[bool] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        page: int = 1,
        per_page: int = 50,
        sort_by: str = "created_at",
        sort_order: str = "desc",
    ) -> dict[str, Any]:
        """Lista leads com filtros combináveis, ordenação e paginação."""
        page, per_page = self._validate_page(page, per_page)
        filter_data = dict(filters or {})

        # Argumentos explícitos têm precedência sobre o dicionário filters.
        values = {
            "campaign_id": campaign_id,
            "status": status,
            "search": search,
            "niche": niche,
            "location": location,
            "has_instagram": has_instagram,
            "has_phone": has_phone,
            "date_from": date_from,
            "date_to": date_to,
        }
        for key, value in values.items():
            if value is not None:
                filter_data[key] = value

        if sort_by not in _ALLOWED_SORT_FIELDS:
            raise ValidationError("Campo de ordenação não permitido.")
        normalized_order = str(sort_order).strip().lower()
        if normalized_order not in {"asc", "desc"}:
            raise ValidationError("sort_order deve ser 'asc' ou 'desc'.")

        clauses: list[str] = []
        params: list[Any] = []

        selected_campaign = filter_data.get("campaign_id")
        if selected_campaign not in (None, ""):
            clauses.append("l.campaign_id = ?")
            params.append(self._validate_id(selected_campaign, "campaign_id"))

        selected_status = filter_data.get("status")
        if selected_status:
            if selected_status not in VALID_LEAD_STATUSES:
                raise ValidationError("Status do lead inválido.")
            clauses.append("l.status = ?")
            params.append(selected_status)

        query_text = self._text(
            filter_data.get("search"), "search", nullable=True, max_length=200
        )
        if query_text:
            pattern = f"%{self._escape_like(query_text)}%"
            clauses.append(
                "(l.name LIKE ? ESCAPE '!' OR "
                "COALESCE(l.phone_raw, '') LIKE ? ESCAPE '!' OR "
                "COALESCE(l.phone_e164, '') LIKE ? ESCAPE '!' OR "
                "COALESCE(l.instagram_handle, '') LIKE ? ESCAPE '!' OR "
                "COALESCE(l.address, '') LIKE ? ESCAPE '!' OR "
                "COALESCE(c.name, '') LIKE ? ESCAPE '!')"
            )
            params.extend([pattern] * 6)

        selected_niche = self._text(
            filter_data.get("niche"), "niche", nullable=True, max_length=200
        )
        if selected_niche:
            clauses.append("COALESCE(l.category, '') LIKE ? ESCAPE '!'")
            params.append(f"%{self._escape_like(selected_niche)}%")

        selected_location = self._text(
            filter_data.get("location"), "location", nullable=True, max_length=200
        )
        if selected_location:
            clauses.append("COALESCE(l.address, '') LIKE ? ESCAPE '!'")
            params.append(f"%{self._escape_like(selected_location)}%")

        for field, column in (
            ("has_instagram", "l.instagram_handle"),
            ("has_phone", "l.phone_e164"),
        ):
            selected = filter_data.get(field)
            if selected is not None:
                truthy = self._as_bool(selected, field)
                if truthy:
                    clauses.append(f"{column} IS NOT NULL AND {column} <> ''")
                else:
                    clauses.append(f"({column} IS NULL OR {column} = '')")

        start_date = self._validate_date_filter(filter_data.get("date_from"), "date_from")
        end_date = self._validate_date_filter(filter_data.get("date_to"), "date_to")
        if start_date:
            clauses.append("substr(l.created_at, 1, 10) >= ?")
            params.append(start_date)
        if end_date:
            clauses.append("substr(l.created_at, 1, 10) <= ?")
            params.append(end_date)
        if start_date and end_date and start_date > end_date:
            raise ValidationError("date_from não pode ser posterior a date_to.")

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        offset = (page - 1) * per_page
        order_expression = _ALLOWED_SORT_FIELDS[sort_by]

        with self._connect() as connection:
            total = int(connection.execute(
                f"""SELECT COUNT(*) FROM leads l
                    JOIN campaigns c ON c.id = l.campaign_id
                    {where_sql}""",
                params,
            ).fetchone()[0])
            rows = connection.execute(
                f"""SELECT l.*, c.name AS campaign_name,
                           c.niche AS campaign_niche,
                           c.location AS campaign_location
                    FROM leads l
                    JOIN campaigns c ON c.id = l.campaign_id
                    {where_sql}
                    ORDER BY {order_expression} {normalized_order.upper()}, l.id DESC
                    LIMIT ? OFFSET ?""",
                [*params, per_page, offset],
            ).fetchall()

        pages = (total + per_page - 1) // per_page
        return {
            "items": [dict(row) for row in rows],
            "pagination": {
                "page": page,
                "per_page": per_page,
                "total": total,
                "pages": pages,
                "has_next": page < pages,
                "has_prev": page > 1 and total > 0,
            },
            "filters": filter_data,
        }

    def update(self, lead_id: int, fields: Mapping[str, Any]) -> Optional[dict[str, Any]]:
        """Atualiza campos permitidos e registra mudança de status no histórico."""
        parsed_id = self._validate_id(lead_id)
        if not isinstance(fields, Mapping) or not fields:
            raise ValidationError("Informe ao menos um campo para atualização.")

        aliases = {
            "nome_negocio": "name",
            "telefone": "phone_raw",
            "phone": "phone_raw",
            "nicho_busca": "category",
            "endereco_busca": "address",
            "status_funil": "status",
            "instagram": "instagram_url",
        }
        normalized_fields = {aliases.get(key, key): value for key, value in fields.items()}
        unknown = set(normalized_fields) - _ALLOWED_UPDATE_FIELDS
        if unknown:
            names = ", ".join(sorted(str(item) for item in unknown))
            raise ValidationError(f"Campos não permitidos para atualização: {names}.")

        with self._connect() as connection:
            current_row = connection.execute(
                "SELECT * FROM leads WHERE id = ?", (parsed_id,)
            ).fetchone()
            if current_row is None:
                return None
            current = dict(current_row)

            updates: dict[str, Any] = {}
            for field, value in normalized_fields.items():
                if field == "name":
                    normalized = normalize_name(value)
                    if not normalized:
                        raise ValidationError("O nome do estabelecimento é obrigatório.")
                    updates[field] = normalized
                elif field == "category":
                    updates[field] = self._text(
                        value, field, nullable=True, max_length=200
                    )
                elif field == "address":
                    updates[field] = normalize_address(value)
                elif field in {"phone_raw", "phone_e164"}:
                    raw = self._text(value, "phone_raw", nullable=True, max_length=80)
                    updates["phone_raw"] = raw
                    updates["phone_e164"] = normalize_phone(raw) if raw else None
                elif field in {"instagram_url", "instagram_handle"}:
                    url, handle = normalize_instagram(value)
                    updates["instagram_url"] = url
                    updates["instagram_handle"] = handle
                elif field == "website_url":
                    updates[field] = normalize_website(value)
                elif field == "google_maps_url":
                    updates[field] = normalize_google_maps_url(value)
                elif field == "google_place_id":
                    updates[field] = self._text(
                        value, field, nullable=True, max_length=300
                    )
                elif field == "status":
                    if value not in VALID_LEAD_STATUSES:
                        raise ValidationError("Status do lead inválido.")
                    updates[field] = value
                elif field == "notes":
                    updates[field] = self._text(
                        value, field, nullable=True, max_length=10000
                    )
                elif field == "follow_up_at":
                    updates[field] = self._validate_iso_datetime(value, field)

            if not updates:
                raise ValidationError("Nenhum campo válido foi informado.")

            merged = dict(current)
            merged.update(updates)
            identity_fields = {
                "name", "address", "phone_e164", "instagram_handle",
                "google_place_id",
            }
            if identity_fields.intersection(updates):
                new_key = self._dedupe_key(merged)
                duplicate = self._find_duplicate(
                    connection,
                    int(current["campaign_id"]),
                    merged,
                    new_key,
                    exclude_id=parsed_id,
                )
                if duplicate:
                    raise ConflictError(
                        "A alteração identifica um lead já existente nesta campanha."
                    )
                updates["dedupe_key"] = new_key

            previous_status = current["status"]
            updates["updated_at"] = utc_now()
            assignments = ", ".join(f"{field} = ?" for field in updates)
            try:
                connection.execute(
                    f"UPDATE leads SET {assignments} WHERE id = ?",
                    [*updates.values(), parsed_id],
                )
            except sqlite3.IntegrityError as exc:
                raise ConflictError(
                    "A atualização criaria uma duplicidade ou violaria uma restrição."
                ) from exc

            new_status = updates.get("status", previous_status)
            if new_status != previous_status:
                now = utc_now()
                metadata = json.dumps(
                    {"from": previous_status, "to": new_status},
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                connection.execute(
                    """INSERT INTO interactions
                       (lead_id, type, content, metadata_json, created_at)
                       VALUES (?, 'status_changed', ?, ?, ?)""",
                    (
                        parsed_id,
                        f"Status alterado de {previous_status} para {new_status}.",
                        metadata,
                        now,
                    ),
                )
                if new_status == "contatado":
                    connection.execute(
                        """UPDATE leads
                           SET contacted_at = COALESCE(contacted_at, ?),
                               first_contacted_at = COALESCE(first_contacted_at, ?)
                           WHERE id = ?""",
                        (now, now, parsed_id),
                    )

            return self._fetch_with_campaign(connection, parsed_id)

    def delete(self, lead_id: int) -> bool:
        parsed_id = self._validate_id(lead_id)
        with self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM leads WHERE id = ?", (parsed_id,)
            )
            return cursor.rowcount > 0

    def bulk_update(
        self,
        lead_ids: list[int],
        fields: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Atualiza em lote, com validação e transação única.

        Para evitar efeitos inesperados, ações em lote aceitam somente status e
        observações. Mudança de campanha e de identidade permanecem individuais.
        """
        ids = self._normalize_ids(lead_ids)
        if not isinstance(fields, Mapping) or not fields:
            raise ValidationError("Informe os campos da atualização em lote.")
        allowed = {"status", "notes"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValidationError(
                "Atualização em lote permite somente status e notes."
            )

        updates: dict[str, Any] = {}
        if "status" in fields:
            if fields["status"] not in VALID_LEAD_STATUSES:
                raise ValidationError("Status do lead inválido.")
            updates["status"] = fields["status"]
        if "notes" in fields:
            updates["notes"] = self._text(
                fields["notes"], "notes", nullable=True, max_length=10000
            )
        if not updates:
            raise ValidationError("Nenhum campo válido foi informado.")

        updated = 0
        not_found = 0
        now = utc_now()
        with self._connect() as connection:
            for lead_id in ids:
                current = connection.execute(
                    "SELECT status FROM leads WHERE id = ?", (lead_id,)
                ).fetchone()
                if current is None:
                    not_found += 1
                    continue
                previous_status = current["status"]
                row_updates = dict(updates)
                row_updates["updated_at"] = now
                assignments = ", ".join(
                    f"{field} = ?" for field in row_updates
                )
                connection.execute(
                    f"UPDATE leads SET {assignments} WHERE id = ?",
                    [*row_updates.values(), lead_id],
                )
                if "status" in updates and previous_status != updates["status"]:
                    metadata = json.dumps(
                        {"from": previous_status, "to": updates["status"]},
                        ensure_ascii=False,
                    )
                    connection.execute(
                        """INSERT INTO interactions
                           (lead_id, type, content, metadata_json, created_at)
                           VALUES (?, 'status_changed', ?, ?, ?)""",
                        (
                            lead_id,
                            f"Status alterado de {previous_status} para {updates['status']} em lote.",
                            metadata,
                            now,
                        ),
                    )
                    if updates["status"] == "contatado":
                        connection.execute(
                            """UPDATE leads
                               SET contacted_at = COALESCE(contacted_at, ?),
                                   first_contacted_at = COALESCE(first_contacted_at, ?)
                               WHERE id = ?""",
                            (now, now, lead_id),
                        )
                updated += 1

        return {
            "requested": len(ids),
            "updated": updated,
            "not_found": not_found,
            "skipped": not_found,
        }

    def bulk_delete(self, lead_ids: list[int]) -> dict[str, int]:
        ids = self._normalize_ids(lead_ids)
        deleted = 0
        with self._connect() as connection:
            placeholders = ",".join("?" for _ in ids)
            cursor = connection.execute(
                f"DELETE FROM leads WHERE id IN ({placeholders})", ids
            )
            deleted = cursor.rowcount
        return {
            "requested": len(ids),
            "deleted": deleted,
            "not_found": len(ids) - deleted,
        }

    # ------------------------------------------------------------------
    # Consultas auxiliares
    # ------------------------------------------------------------------

    def count_by_status(
        self,
        *,
        campaign_id: Optional[int] = None,
    ) -> dict[str, int]:
        clauses: list[str] = []
        params: list[Any] = []
        if campaign_id is not None:
            clauses.append("campaign_id = ?")
            params.append(self._validate_id(campaign_id, "campaign_id"))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT status, COUNT(*) AS amount FROM leads {where} GROUP BY status",
                params,
            ).fetchall()
        counts = {status: 0 for status in VALID_LEAD_STATUSES}
        counts.update({row["status"]: int(row["amount"]) for row in rows})
        return counts

    def list_interactions(
        self,
        lead_id: int,
        *,
        page: int = 1,
        per_page: int = 50,
    ) -> dict[str, Any]:
        parsed_id = self._validate_id(lead_id)
        page, per_page = self._validate_page(page, per_page)
        offset = (page - 1) * per_page
        with self._connect() as connection:
            exists = connection.execute(
                "SELECT id FROM leads WHERE id = ?", (parsed_id,)
            ).fetchone()
            if exists is None:
                raise NotFoundError("Lead não encontrado.")
            total = int(connection.execute(
                "SELECT COUNT(*) FROM interactions WHERE lead_id = ?",
                (parsed_id,),
            ).fetchone()[0])
            rows = connection.execute(
                """SELECT * FROM interactions WHERE lead_id = ?
                   ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?""",
                (parsed_id, per_page, offset),
            ).fetchall()
        pages = (total + per_page - 1) // per_page
        return {
            "items": [dict(row) for row in rows],
            "pagination": {
                "page": page, "per_page": per_page, "total": total,
                "pages": pages, "has_next": page < pages,
                "has_prev": page > 1 and total > 0,
            },
        }

    def add_interaction(
        self,
        lead_id: int,
        interaction_type: str,
        content: Optional[str] = None,
        metadata: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        parsed_id = self._validate_id(lead_id)
        allowed_types = {
            "note", "message_generated", "message_edited",
            "whatsapp_opened", "contact_confirmed", "response_received",
            "meeting_scheduled", "status_changed", "legacy_follow_up",
        }
        if interaction_type not in allowed_types:
            raise ValidationError("Tipo de interação inválido.")
        cleaned_content = self._text(
            content, "content", nullable=True, max_length=10000
        )
        if metadata is not None and not isinstance(metadata, Mapping):
            raise ValidationError("metadata deve ser um objeto.")
        metadata_json = json.dumps(
            dict(metadata or {}), ensure_ascii=False, separators=(",", ":")
        )
        now = utc_now()
        with self._connect() as connection:
            if connection.execute(
                "SELECT id FROM leads WHERE id = ?", (parsed_id,)
            ).fetchone() is None:
                raise NotFoundError("Lead não encontrado.")
            cursor = connection.execute(
                """INSERT INTO interactions
                   (lead_id, type, content, metadata_json, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (parsed_id, interaction_type, cleaned_content, metadata_json, now),
            )
            row = connection.execute(
                "SELECT * FROM interactions WHERE id = ?",
                (cursor.lastrowid,),
            ).fetchone()
            return dict(row)

    @staticmethod
    def _escape_like(value: str) -> str:
        return value.replace("!", "!!").replace("%", "!%").replace("_", "!_")

    @staticmethod
    def _as_bool(value: Any, field: str) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, int) and value in (0, 1):
            return bool(value)
        normalized = str(value).strip().lower()
        if normalized in {"1", "true", "yes", "sim", "on"}:
            return True
        if normalized in {"0", "false", "no", "não", "nao", "off"}:
            return False
        raise ValidationError(f"O filtro '{field}' deve ser booleano.")

    @staticmethod
    def _validate_date_filter(value: Any, field: str) -> Optional[str]:
        if value in (None, ""):
            return None
        if not isinstance(value, str) or len(value) != 10:
            raise ValidationError(f"{field} deve estar no formato YYYY-MM-DD.")
        try:
            from datetime import date
            date.fromisoformat(value)
        except ValueError as exc:
            raise ValidationError(f"{field} contém uma data inválida.") from exc
        return value

    @staticmethod
    def _validate_iso_datetime(value: Any, field: str) -> Optional[str]:
        if value in (None, ""):
            return None
        if not isinstance(value, str):
            raise ValidationError(f"{field} deve ser uma data/hora ISO 8601.")
        from datetime import datetime
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValidationError(
                f"{field} deve estar no formato ISO 8601."
            ) from exc
        if parsed.tzinfo is None:
            raise ValidationError(
                f"{field} deve incluir fuso horário explícito."
            )
        return parsed.isoformat().replace("+00:00", "Z")

    @staticmethod
    def _normalize_ids(lead_ids: list[int]) -> list[int]:
        if not isinstance(lead_ids, (list, tuple, set)) or not lead_ids:
            raise ValidationError("Selecione ao menos um lead.")
        if len(lead_ids) > _MAX_BULK_SIZE:
            raise ValidationError(
                f"O limite de operação em lote é {_MAX_BULK_SIZE} leads."
            )
        unique: set[int] = set()
        for value in lead_ids:
            if isinstance(value, bool):
                raise ValidationError("A seleção contém um identificador inválido.")
            try:
                parsed = int(value)
            except (TypeError, ValueError) as exc:
                raise ValidationError(
                    "A seleção contém um identificador inválido."
                ) from exc
            if parsed <= 0:
                raise ValidationError("Os identificadores devem ser positivos.")
            unique.add(parsed)
        return sorted(unique)


__all__ = ["LeadRepository"]

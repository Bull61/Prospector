"""Repositório SQLite para templates de mensagens do ProspectorLocal v2.

Responsabilidades:
- criar templates globais ou vinculados a uma campanha;
- consultar e listar templates com filtros e paginação;
- atualizar prompts e metadados, versionando alterações de conteúdo;
- ativar/desativar e excluir templates;
- resolver o template ativo de uma campanha, com fallback global.

Este módulo executa somente persistência e validações locais. A montagem do
prompt, a chamada ao Gemini e as regras de fallback ficam na camada de serviços.

O esquema esperado é o definido em ``src.database.SCHEMA_SQL``. Inicialize o
banco antes de usar o repositório chamando ``init_db()``.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Mapping, Optional

try:
    from src.database import (
        ConflictError,
        NotFoundError,
        ValidationError,
        get_db_connection,
        utc_now,
    )
except ImportError:  # Compatibilidade quando src/ estiver diretamente no sys.path.
    from database import (  # type: ignore
        ConflictError,
        NotFoundError,
        ValidationError,
        get_db_connection,
        utc_now,
    )


MAX_NAME_LENGTH = 120
MAX_SYSTEM_PROMPT_LENGTH = 20_000
MAX_USER_PROMPT_LENGTH = 30_000
MAX_PER_PAGE = 200
DEFAULT_PER_PAGE = 20

_ALLOWED_SORT_FIELDS = {
    "id": "mt.id",
    "name": "mt.name",
    "version": "mt.version",
    "is_active": "mt.is_active",
    "created_at": "mt.created_at",
    "updated_at": "mt.updated_at",
}

_UPDATE_FIELDS = {"name", "system_prompt", "user_prompt"}


class TemplateRepository:
    """Acesso à tabela ``message_templates``.

    Args:
        db_path: caminho opcional para banco SQLite específico. É útil para
            testes e ferramentas de manutenção. Sem argumento, usa o destino
            v2 configurado em ``src.database``.
    """

    def __init__(self, db_path: Optional[str | Path] = None) -> None:
        self.db_path = Path(db_path).expanduser() if db_path else None

    def _connect(self):
        return get_db_connection(self.db_path)

    # ------------------------------------------------------------------
    # Validação e transformação
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_id(value: Any, field: str = "template_id") -> int:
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
    def _clean_text(
        value: Any,
        *,
        field: str,
        required: bool = True,
        max_length: int,
    ) -> Optional[str]:
        if value is None:
            if required:
                raise ValidationError(f"O campo '{field}' é obrigatório.")
            return None
        if not isinstance(value, str):
            raise ValidationError(f"O campo '{field}' deve ser textual.")
        cleaned = value.strip()
        if required and not cleaned:
            raise ValidationError(f"O campo '{field}' é obrigatório.")
        if len(cleaned) > max_length:
            raise ValidationError(
                f"O campo '{field}' não pode exceder {max_length} caracteres."
            )
        return cleaned or (None if not required else "")

    @staticmethod
    def _validate_campaign_id(value: Any) -> Optional[int]:
        if value is None or value == "":
            return None
        if isinstance(value, bool):
            raise ValidationError("campaign_id deve ser um inteiro positivo ou null.")
        try:
            parsed = int(value)
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                "campaign_id deve ser um inteiro positivo ou null."
            ) from exc
        if parsed <= 0:
            raise ValidationError("campaign_id deve ser maior que zero.")
        return parsed

    @staticmethod
    def _validate_page(page: Any, per_page: Any) -> tuple[int, int]:
        if isinstance(page, bool) or isinstance(per_page, bool):
            raise ValidationError("Página e per_page devem ser números inteiros.")
        try:
            parsed_page = int(page)
            parsed_per_page = int(per_page)
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                "Página e per_page devem ser números inteiros."
            ) from exc
        if parsed_page < 1:
            raise ValidationError("A página deve ser maior ou igual a 1.")
        if not 1 <= parsed_per_page <= MAX_PER_PAGE:
            raise ValidationError(
                f"per_page deve estar entre 1 e {MAX_PER_PAGE}."
            )
        return parsed_page, parsed_per_page

    @staticmethod
    def _validate_active(value: Any) -> int:
        if isinstance(value, bool):
            return int(value)
        if value in (0, 1):
            return int(value)
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"1", "true", "yes", "on", "ativo", "ativa"}:
                return 1
            if normalized in {"0", "false", "no", "off", "inativo", "inativa"}:
                return 0
        raise ValidationError("is_active deve ser booleano.")

    @staticmethod
    def _escape_like(value: str) -> str:
        return value.replace("!", "!!").replace("%", "!%").replace("_", "!_")

    @staticmethod
    def _decode_row(row: Optional[sqlite3.Row]) -> Optional[dict[str, Any]]:
        if row is None:
            return None
        result = dict(row)
        result["is_active"] = bool(result.get("is_active", 0))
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

    def _ensure_campaign_exists(
        self, connection: sqlite3.Connection, campaign_id: Optional[int]
    ) -> None:
        if campaign_id is None:
            return
        row = connection.execute(
            "SELECT id FROM campaigns WHERE id = ?", (campaign_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError("Campanha não encontrada.")

    # ------------------------------------------------------------------
    # Criação e consulta
    # ------------------------------------------------------------------

    def create(self, data: Mapping[str, Any]) -> dict[str, Any]:
        """Cria template global ou associado a uma campanha.

        Campos obrigatórios: ``name``, ``system_prompt`` e ``user_prompt``.
        ``campaign_id`` ausente ou null significa template global.
        """
        if not isinstance(data, Mapping):
            raise ValidationError("Os dados do template devem ser um objeto.")

        name = self._clean_text(
            data.get("name"),
            field="name",
            required=True,
            max_length=MAX_NAME_LENGTH,
        )
        system_prompt = self._clean_text(
            data.get("system_prompt"),
            field="system_prompt",
            required=True,
            max_length=MAX_SYSTEM_PROMPT_LENGTH,
        )
        user_prompt = self._clean_text(
            data.get("user_prompt"),
            field="user_prompt",
            required=True,
            max_length=MAX_USER_PROMPT_LENGTH,
        )
        campaign_id = self._validate_campaign_id(data.get("campaign_id"))
        is_active = self._validate_active(data.get("is_active", True))
        now = utc_now()

        try:
            with self._connect() as connection:
                self._ensure_campaign_exists(connection, campaign_id)
                cursor = connection.execute(
                    """INSERT INTO message_templates
                       (campaign_id, name, system_prompt, user_prompt, version,
                        is_active, created_at, updated_at)
                       VALUES (?, ?, ?, ?, 1, ?, ?, ?)""",
                    (
                        campaign_id,
                        name,
                        system_prompt,
                        user_prompt,
                        is_active,
                        now,
                        now,
                    ),
                )
                row = connection.execute(
                    "SELECT * FROM message_templates WHERE id = ?",
                    (cursor.lastrowid,),
                ).fetchone()
                return self._decode_row(row) or {}
        except sqlite3.IntegrityError as exc:
            raise ConflictError(f"Não foi possível criar o template: {exc}") from exc

    def get_by_id(self, template_id: Any) -> Optional[dict[str, Any]]:
        parsed_id = self._validate_id(template_id)
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM message_templates WHERE id = ?", (parsed_id,)
            ).fetchone()
            return self._decode_row(row)

    def get_by_name(
        self,
        name: str,
        *,
        campaign_id: Optional[int] = None,
        include_inactive: bool = False,
    ) -> Optional[dict[str, Any]]:
        """Busca template por nome dentro do escopo informado.

        Para buscar um template global, use ``campaign_id=None``. O método
        compara o nome sem diferenciar maiúsculas/minúsculas.
        """
        cleaned_name = self._clean_text(
            name,
            field="name",
            required=True,
            max_length=MAX_NAME_LENGTH,
        )
        parsed_campaign_id = self._validate_campaign_id(campaign_id)
        clauses = ["name = ? COLLATE NOCASE"]
        params: list[Any] = [cleaned_name]
        if parsed_campaign_id is None:
            clauses.append("campaign_id IS NULL")
        else:
            clauses.append("campaign_id = ?")
            params.append(parsed_campaign_id)
        if not include_inactive:
            clauses.append("is_active = 1")

        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM message_templates WHERE "
                + " AND ".join(clauses)
                + " ORDER BY updated_at DESC, id DESC LIMIT 1",
                params,
            ).fetchone()
            return self._decode_row(row)

    def list(
        self,
        *,
        campaign_id: Optional[int] = None,
        include_global: bool = True,
        all_scopes: bool = False,
        is_active: Optional[bool] = None,
        search: Optional[str] = None,
        page: int = 1,
        per_page: int = DEFAULT_PER_PAGE,
        sort_by: str = "updated_at",
        sort_order: str = "desc",
    ) -> dict[str, Any]:
        """Lista templates com paginação e filtros.

        Quando ``campaign_id`` é informado e ``include_global`` é true,
        retorna templates daquela campanha e templates globais. Quando o ID
        é null, retorna apenas os globais. ``all_scopes=True`` ignora o filtro
        de campanha e lista templates globais e específicos de qualquer campanha.
        """
        parsed_page, parsed_per_page = self._validate_page(page, per_page)
        parsed_campaign_id = self._validate_campaign_id(campaign_id)
        if not isinstance(include_global, bool):
            raise ValidationError("include_global deve ser booleano.")
        if not isinstance(all_scopes, bool):
            raise ValidationError("all_scopes deve ser booleano.")
        if is_active is not None and not isinstance(is_active, bool):
            raise ValidationError("is_active deve ser booleano ou null.")
        if sort_by not in _ALLOWED_SORT_FIELDS:
            raise ValidationError("Campo de ordenação não permitido.")
        normalized_order = str(sort_order).strip().lower()
        if normalized_order not in {"asc", "desc"}:
            raise ValidationError("sort_order deve ser asc ou desc.")

        clauses: list[str] = []
        params: list[Any] = []
        if not all_scopes:
            if parsed_campaign_id is None:
                clauses.append("mt.campaign_id IS NULL")
            elif include_global:
                clauses.append("(mt.campaign_id = ? OR mt.campaign_id IS NULL)")
                params.append(parsed_campaign_id)
            else:
                clauses.append("mt.campaign_id = ?")
                params.append(parsed_campaign_id)

        if is_active is not None:
            clauses.append("mt.is_active = ?")
            params.append(int(is_active))

        if search and search.strip():
            pattern = f"%{self._escape_like(search.strip())}%"
            clauses.append(
                "(mt.name LIKE ? ESCAPE '!' "
                "OR mt.system_prompt LIKE ? ESCAPE '!' "
                "OR mt.user_prompt LIKE ? ESCAPE '!')"
            )
            params.extend((pattern, pattern, pattern))

        where_sql = "WHERE " + " AND ".join(clauses) if clauses else ""
        offset = (parsed_page - 1) * parsed_per_page
        order_sql = _ALLOWED_SORT_FIELDS[sort_by]

        with self._connect() as connection:
            total = connection.execute(
                f"SELECT COUNT(*) FROM message_templates mt {where_sql}", params
            ).fetchone()[0]
            rows = connection.execute(
                f"""SELECT mt.*,
                           c.name AS campaign_name
                    FROM message_templates mt
                    LEFT JOIN campaigns c ON c.id = mt.campaign_id
                    {where_sql}
                    ORDER BY {order_sql} {normalized_order}, mt.id DESC
                    LIMIT ? OFFSET ?""",
                [*params, parsed_per_page, offset],
            ).fetchall()

        return {
            "items": [self._decode_row(row) for row in rows],
            "pagination": self._pagination(total, parsed_page, parsed_per_page),
        }

    def resolve_for_campaign(
        self,
        campaign_id: Any,
        *,
        template_id: Optional[Any] = None,
    ) -> Optional[dict[str, Any]]:
        """Resolve template para uso na campanha.

        Se ``template_id`` for informado, ele deve estar ativo e ser global ou
        pertencer à campanha solicitada. Sem ID explícito, prioriza o template
        ativo mais recentemente atualizado da campanha e, depois, um global.
        """
        parsed_campaign_id = self._validate_id(campaign_id, "campaign_id")
        parsed_template_id = (
            self._validate_id(template_id) if template_id is not None else None
        )

        with self._connect() as connection:
            self._ensure_campaign_exists(connection, parsed_campaign_id)
            if parsed_template_id is not None:
                row = connection.execute(
                    """SELECT * FROM message_templates
                       WHERE id = ? AND is_active = 1
                         AND (campaign_id = ? OR campaign_id IS NULL)""",
                    (parsed_template_id, parsed_campaign_id),
                ).fetchone()
                if row is None:
                    raise NotFoundError(
                        "Template ativo não encontrado para esta campanha."
                    )
                return self._decode_row(row)

            row = connection.execute(
                """SELECT * FROM message_templates
                   WHERE campaign_id = ? AND is_active = 1
                   ORDER BY updated_at DESC, id DESC LIMIT 1""",
                (parsed_campaign_id,),
            ).fetchone()
            if row is None:
                row = connection.execute(
                    """SELECT * FROM message_templates
                       WHERE campaign_id IS NULL AND is_active = 1
                       ORDER BY updated_at DESC, id DESC LIMIT 1"""
                ).fetchone()
            return self._decode_row(row)

    # ------------------------------------------------------------------
    # Atualização, ativação e exclusão
    # ------------------------------------------------------------------

    def update(self, template_id: Any, fields: Mapping[str, Any]) -> dict[str, Any]:
        """Atualiza metadados/prompts e incrementa versão se conteúdo mudar.

        A versão é incrementada somente quando ``system_prompt`` ou
        ``user_prompt`` muda. Renomear ou ativar/desativar não altera a versão
        do conteúdo do prompt.
        """
        parsed_id = self._validate_id(template_id)
        if not isinstance(fields, Mapping):
            raise ValidationError("Os campos de atualização devem ser um objeto.")
        unknown = set(fields) - _UPDATE_FIELDS
        if unknown:
            raise ValidationError(
                "Campos não permitidos: " + ", ".join(sorted(unknown))
            )
        if not fields:
            raise ValidationError("Nenhum campo para atualização foi informado.")

        updates: dict[str, Any] = {}
        if "name" in fields:
            updates["name"] = self._clean_text(
                fields["name"],
                field="name",
                required=True,
                max_length=MAX_NAME_LENGTH,
            )
        if "system_prompt" in fields:
            updates["system_prompt"] = self._clean_text(
                fields["system_prompt"],
                field="system_prompt",
                required=True,
                max_length=MAX_SYSTEM_PROMPT_LENGTH,
            )
        if "user_prompt" in fields:
            updates["user_prompt"] = self._clean_text(
                fields["user_prompt"],
                field="user_prompt",
                required=True,
                max_length=MAX_USER_PROMPT_LENGTH,
            )

        now = utc_now()
        try:
            with self._connect() as connection:
                current = connection.execute(
                    "SELECT * FROM message_templates WHERE id = ?", (parsed_id,)
                ).fetchone()
                if current is None:
                    raise NotFoundError("Template não encontrado.")

                content_changed = any(
                    key in updates and updates[key] != current[key]
                    for key in ("system_prompt", "user_prompt")
                )
                assignments = [f"{key} = ?" for key in updates]
                values = list(updates.values())
                assignments.append("updated_at = ?")
                values.append(now)
                if content_changed:
                    assignments.append("version = version + 1")
                values.append(parsed_id)

                connection.execute(
                    "UPDATE message_templates SET "
                    + ", ".join(assignments)
                    + " WHERE id = ?",
                    values,
                )
                row = connection.execute(
                    "SELECT * FROM message_templates WHERE id = ?", (parsed_id,)
                ).fetchone()
                return self._decode_row(row) or {}
        except sqlite3.IntegrityError as exc:
            raise ConflictError(f"Não foi possível atualizar o template: {exc}") from exc

    def set_active(self, template_id: Any, is_active: Any) -> dict[str, Any]:
        """Ativa ou desativa um template sem alterar sua versão de prompt."""
        parsed_id = self._validate_id(template_id)
        active_value = self._validate_active(is_active)
        now = utc_now()
        with self._connect() as connection:
            cursor = connection.execute(
                """UPDATE message_templates
                   SET is_active = ?, updated_at = ? WHERE id = ?""",
                (active_value, now, parsed_id),
            )
            if cursor.rowcount == 0:
                raise NotFoundError("Template não encontrado.")
            row = connection.execute(
                "SELECT * FROM message_templates WHERE id = ?", (parsed_id,)
            ).fetchone()
            return self._decode_row(row) or {}

    def activate(self, template_id: Any) -> dict[str, Any]:
        return self.set_active(template_id, True)

    def deactivate(self, template_id: Any) -> dict[str, Any]:
        return self.set_active(template_id, False)

    def delete(self, template_id: Any) -> bool:
        """Exclui template; retorna True se um registro foi removido."""
        parsed_id = self._validate_id(template_id)
        with self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM message_templates WHERE id = ?", (parsed_id,)
            )
            return cursor.rowcount > 0

    def count(
        self,
        *,
        campaign_id: Optional[int] = None,
        is_active: Optional[bool] = None,
    ) -> int:
        """Retorna quantidade de templates no escopo solicitado."""
        parsed_campaign_id = self._validate_campaign_id(campaign_id)
        clauses: list[str] = []
        params: list[Any] = []
        if parsed_campaign_id is None:
            clauses.append("campaign_id IS NULL")
        else:
            clauses.append("campaign_id = ?")
            params.append(parsed_campaign_id)
        if is_active is not None:
            if not isinstance(is_active, bool):
                raise ValidationError("is_active deve ser booleano ou null.")
            clauses.append("is_active = ?")
            params.append(int(is_active))
        with self._connect() as connection:
            return int(
                connection.execute(
                    "SELECT COUNT(*) FROM message_templates WHERE "
                    + " AND ".join(clauses),
                    params,
                ).fetchone()[0]
            )

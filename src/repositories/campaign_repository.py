"""Repositório de persistência para campanhas do ProspectorLocal v2.

Este módulo concentra exclusivamente as consultas SQL relacionadas a
campanhas. Regras de negócio mais amplas (por exemplo, impedir a exclusão de
uma campanha em execução) devem permanecer na camada de serviços.

Uso recomendado:
    repository = CampaignRepository()
    campaign = repository.create({...})
    result = repository.list(status="active", page=1, per_page=20)

A conexão e o esquema são fornecidos por src.database. O repositório não
inicializa nem migra o banco automaticamente: a aplicação deve chamar
init_db() durante sua inicialização.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Mapping, Optional

try:
    from src.database import (
        VALID_CAMPAIGN_STATUSES,
        ValidationError,
        get_db_connection,
        utc_now,
    )
except ImportError:  # Compatibilidade quando src/ está diretamente no sys.path.
    from database import (  # type: ignore
        VALID_CAMPAIGN_STATUSES,
        ValidationError,
        get_db_connection,
        utc_now,
    )


_ALLOWED_UPDATE_FIELDS = {
    "name",
    "niche",
    "location",
    "description",
    "status",
}
_ALLOWED_SORT_FIELDS = {
    "id",
    "name",
    "niche",
    "location",
    "status",
    "created_at",
    "updated_at",
    "lead_count",
}
_MAX_PER_PAGE = 200


class CampaignRepository:
    """Acesso ao SQLite para a entidade ``campaigns``.

    Args:
        db_path: Caminho opcional para um banco específico. Útil em testes.
                 Quando omitido, utiliza o caminho v2 configurado em
                 ``src.database``.
    """

    def __init__(self, db_path: Optional[str | Path] = None) -> None:
        self.db_path = Path(db_path).expanduser() if db_path else None

    def _connect(self):
        """Abre uma conexão com as configurações centrais do projeto."""
        return get_db_connection(self.db_path)

    @staticmethod
    def _clean_text(value: Any, *, field: str, nullable: bool = False) -> Optional[str]:
        if value is None:
            if nullable:
                return None
            return ""
        if not isinstance(value, (str, int, float)):
            raise ValidationError(f"O campo '{field}' deve ser textual.")
        cleaned = str(value).strip()
        if not cleaned and nullable:
            return None
        return cleaned

    @staticmethod
    def _validate_id(campaign_id: Any) -> int:
        if isinstance(campaign_id, bool):
            raise ValidationError("Identificador de campanha inválido.")
        try:
            parsed = int(campaign_id)
        except (TypeError, ValueError) as exc:
            raise ValidationError("Identificador de campanha inválido.") from exc
        if parsed <= 0:
            raise ValidationError("Identificador de campanha inválido.")
        return parsed

    @staticmethod
    def _escape_like(value: str) -> str:
        """Escapa curingas para que a pesquisa trate a entrada literalmente."""
        return (
            value.replace("!", "!!")
            .replace("%", "!%")
            .replace("_", "!_")
        )

    def create(self, data: Mapping[str, Any]) -> dict[str, Any]:
        """Cria uma campanha e retorna o registro persistido."""
        if not isinstance(data, Mapping):
            raise ValidationError("Os dados da campanha devem ser um objeto.")

        name = self._clean_text(data.get("name"), field="name")
        if not name:
            raise ValidationError("O nome da campanha é obrigatório.")

        niche = self._clean_text(data.get("niche", ""), field="niche") or ""
        location = self._clean_text(data.get("location", ""), field="location") or ""
        description = self._clean_text(
            data.get("description"), field="description", nullable=True
        )
        now = utc_now()

        try:
            with self._connect() as connection:
                cursor = connection.execute(
                    """INSERT INTO campaigns
                       (name, niche, location, description, status, created_at, updated_at)
                       VALUES (?, ?, ?, ?, 'active', ?, ?)""",
                    (name, niche, location, description, now, now),
                )
                row = connection.execute(
                    """SELECT c.*,
                              (SELECT COUNT(*) FROM leads l
                               WHERE l.campaign_id = c.id) AS lead_count,
                              (SELECT COUNT(*) FROM scraping_jobs j
                               WHERE j.campaign_id = c.id) AS job_count
                       FROM campaigns c WHERE c.id = ?""",
                    (cursor.lastrowid,),
                ).fetchone()
                return dict(row)
        except sqlite3.IntegrityError as exc:
            raise ValidationError(f"Não foi possível criar a campanha: {exc}") from exc

    def get_by_id(self, campaign_id: int) -> Optional[dict[str, Any]]:
        """Busca uma campanha por ID, incluindo contagens relacionadas."""
        parsed_id = self._validate_id(campaign_id)
        with self._connect() as connection:
            row = connection.execute(
                """SELECT c.*,
                          (SELECT COUNT(*) FROM leads l
                           WHERE l.campaign_id = c.id) AS lead_count,
                          (SELECT COUNT(*) FROM scraping_jobs j
                           WHERE j.campaign_id = c.id) AS job_count,
                          (SELECT COUNT(*) FROM scraping_jobs j
                           WHERE j.campaign_id = c.id
                             AND j.status IN ('pending', 'running', 'cancel_requested'))
                              AS active_job_count
                   FROM campaigns c
                   WHERE c.id = ?""",
                (parsed_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def get_by_name(self, name: str) -> Optional[dict[str, Any]]:
        """Busca a primeira campanha com nome equivalente sem diferenciar caixa."""
        cleaned_name = self._clean_text(name, field="name")
        if not cleaned_name:
            raise ValidationError("O nome da campanha é obrigatório.")

        with self._connect() as connection:
            row = connection.execute(
                """SELECT c.*,
                          (SELECT COUNT(*) FROM leads l
                           WHERE l.campaign_id = c.id) AS lead_count
                   FROM campaigns c
                   WHERE c.name = ? COLLATE NOCASE
                   ORDER BY c.id ASC
                   LIMIT 1""",
                (cleaned_name,),
            ).fetchone()
            return dict(row) if row is not None else None

    def list(
        self,
        *,
        status: Optional[str] = None,
        search: Optional[str] = None,
        page: int = 1,
        per_page: int = 20,
        sort_by: str = "created_at",
        sort_order: str = "desc",
    ) -> dict[str, Any]:
        """Lista campanhas com pesquisa, ordenação e paginação.

        Retorna ``items`` e metadados de paginação. ``status=None`` inclui
        campanhas ativas e arquivadas.
        """
        if status is not None and status not in VALID_CAMPAIGN_STATUSES:
            raise ValidationError("Status de campanha inválido.")

        if isinstance(page, bool) or not isinstance(page, int) or page < 1:
            raise ValidationError("A página deve ser um inteiro maior que zero.")
        if (
            isinstance(per_page, bool)
            or not isinstance(per_page, int)
            or per_page < 1
            or per_page > _MAX_PER_PAGE
        ):
            raise ValidationError(
                f"per_page deve estar entre 1 e {_MAX_PER_PAGE}."
            )

        if sort_by not in _ALLOWED_SORT_FIELDS:
            raise ValidationError("Campo de ordenação não permitido.")
        normalized_order = sort_order.lower().strip()
        if normalized_order not in {"asc", "desc"}:
            raise ValidationError("A direção de ordenação deve ser asc ou desc.")

        clauses: list[str] = []
        params: list[Any] = []

        if status:
            clauses.append("c.status = ?")
            params.append(status)

        if search and search.strip():
            pattern = f"%{self._escape_like(search.strip())}%"
            clauses.append(
                "(c.name LIKE ? ESCAPE '!' "
                "OR c.niche LIKE ? ESCAPE '!' "
                "OR c.location LIKE ? ESCAPE '!')"
            )
            params.extend((pattern, pattern, pattern))

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        offset = (page - 1) * per_page

        # sort_by é validado por allowlist antes de ser interpolado.
        order_sql = f"c.{sort_by}" if sort_by != "lead_count" else "lead_count"
        query = f"""SELECT c.*,
                           (SELECT COUNT(*) FROM leads l
                            WHERE l.campaign_id = c.id) AS lead_count,
                           (SELECT COUNT(*) FROM scraping_jobs j
                            WHERE j.campaign_id = c.id) AS job_count
                    FROM campaigns c
                    {where_sql}
                    ORDER BY {order_sql} {normalized_order.upper()}, c.id DESC
                    LIMIT ? OFFSET ?"""

        count_query = f"SELECT COUNT(*) FROM campaigns c {where_sql}"

        with self._connect() as connection:
            total = int(connection.execute(count_query, params).fetchone()[0])
            rows = connection.execute(
                query,
                [*params, per_page, offset],
            ).fetchall()

        total_pages = (total + per_page - 1) // per_page
        return {
            "items": [dict(row) for row in rows],
            "pagination": {
                "page": page,
                "per_page": per_page,
                "total": total,
                "pages": total_pages,
                "has_next": page < total_pages,
                "has_prev": page > 1 and total > 0,
            },
        }

    def update(
        self,
        campaign_id: int,
        fields: Mapping[str, Any],
    ) -> Optional[dict[str, Any]]:
        """Atualiza somente os campos permitidos e retorna o registro atualizado."""
        parsed_id = self._validate_id(campaign_id)
        if not isinstance(fields, Mapping):
            raise ValidationError("Os campos de atualização devem ser um objeto.")

        unknown_fields = set(fields.keys()) - _ALLOWED_UPDATE_FIELDS
        if unknown_fields:
            invalid = ", ".join(sorted(str(item) for item in unknown_fields))
            raise ValidationError(f"Campos não permitidos: {invalid}.")
        if not fields:
            raise ValidationError("Nenhum campo foi informado para atualização.")

        updates: dict[str, Any] = {}
        for field, value in fields.items():
            if field == "status":
                if value not in VALID_CAMPAIGN_STATUSES:
                    raise ValidationError("Status de campanha inválido.")
                updates[field] = value
            elif field == "description":
                updates[field] = self._clean_text(
                    value, field=field, nullable=True
                )
            else:
                cleaned = self._clean_text(value, field=field)
                if field == "name" and not cleaned:
                    raise ValidationError("O nome da campanha não pode ficar vazio.")
                updates[field] = cleaned or ""

        updates["updated_at"] = utc_now()
        assignments = ", ".join(f"{field} = ?" for field in updates)
        values = [*updates.values(), parsed_id]

        with self._connect() as connection:
            exists = connection.execute(
                "SELECT 1 FROM campaigns WHERE id = ?", (parsed_id,)
            ).fetchone()
            if exists is None:
                return None

            connection.execute(
                f"UPDATE campaigns SET {assignments} WHERE id = ?",
                values,
            )

        return self.get_by_id(parsed_id)

    def archive(self, campaign_id: int) -> bool:
        """Arquiva a campanha sem remover leads ou histórico."""
        return self.update(campaign_id, {"status": "archived"}) is not None

    def restore(self, campaign_id: int) -> bool:
        """Restaura uma campanha arquivada."""
        return self.update(campaign_id, {"status": "active"}) is not None

    def delete(self, campaign_id: int) -> Optional[dict[str, int]]:
        """Exclui definitivamente a campanha e suas entidades dependentes.

        A confirmação de usuário e as regras de autorização pertencem à camada
        de rotas/serviços. O SQLite aplica os ON DELETE CASCADE do esquema.
        """
        parsed_id = self._validate_id(campaign_id)
        with self._connect() as connection:
            exists = connection.execute(
                "SELECT 1 FROM campaigns WHERE id = ?", (parsed_id,)
            ).fetchone()
            if exists is None:
                return None

            lead_count = int(
                connection.execute(
                    "SELECT COUNT(*) FROM leads WHERE campaign_id = ?",
                    (parsed_id,),
                ).fetchone()[0]
            )
            job_count = int(
                connection.execute(
                    "SELECT COUNT(*) FROM scraping_jobs WHERE campaign_id = ?",
                    (parsed_id,),
                ).fetchone()[0]
            )
            template_count = int(
                connection.execute(
                    "SELECT COUNT(*) FROM message_templates WHERE campaign_id = ?",
                    (parsed_id,),
                ).fetchone()[0]
            )

            connection.execute(
                "DELETE FROM campaigns WHERE id = ?",
                (parsed_id,),
            )

        return {
            "deleted_leads": lead_count,
            "deleted_jobs": job_count,
            "deleted_templates": template_count,
        }

    def count_by_status(self) -> dict[str, int]:
        """Retorna a quantidade de campanhas por status."""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT status, COUNT(*) AS total FROM campaigns GROUP BY status"
            ).fetchall()
        return {str(row["status"]): int(row["total"]) for row in rows}


# Instância padrão opcional para aplicações que preferem injeção simples.
# Recomenda-se, porém, instanciar CampaignRepository explicitamente no serviço.
def get_campaign_repository(
    db_path: Optional[str | Path] = None,
) -> CampaignRepository:
    return CampaignRepository(db_path=db_path)

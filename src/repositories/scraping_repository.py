"""Repositório SQLite para jobs de scraping do ProspectorLocal v2.

Este módulo implementa somente persistência e controle de estado dos jobs.
A execução do Playwright e a lógica de fila pertencem à camada de serviços.

Exemplo:
    repository = ScrapingRepository()
    job = repository.create(
        campaign_id=1,
        niche="Clínicas de estética",
        location="Brasília - DF",
        max_results=100,
    )

    claimed = repository.claim_next_pending()
    repository.add_log(claimed["id"], "Navegador inicializado")
    repository.update_progress(claimed["id"], processed_count=10)

O banco e seu esquema são inicializados por src.database.init_db().
Para testes, pode-se informar db_path apontando para um banco temporário cujo
esquema v2 já tenha sido criado.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Mapping, Optional

try:
    from src.database import (
        VALID_JOB_STATUSES,
        ConflictError,
        NotFoundError,
        ValidationError,
        get_db_connection,
        utc_now,
    )
except ImportError:  # Compatibilidade quando src/ estiver diretamente no sys.path.
    from database import (  # type: ignore
        VALID_JOB_STATUSES,
        ConflictError,
        NotFoundError,
        ValidationError,
        get_db_connection,
        utc_now,
    )


_ACTIVE_STATUSES = {"pending", "running", "cancel_requested"}
_TERMINAL_STATUSES = {"completed", "partial", "failed", "cancelled"}
_ALLOWED_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR"}
_ALLOWED_SORT_FIELDS = {
    "id": "j.id",
    "created_at": "j.created_at",
    "started_at": "j.started_at",
    "finished_at": "j.finished_at",
    "status": "j.status",
    "progress_percent": "j.progress_percent",
    "processed_count": "j.processed_count",
    "inserted_count": "j.inserted_count",
}
_ALLOWED_COUNTER_FIELDS = {
    "processed_count",
    "inserted_count",
    "duplicate_count",
    "updated_count",
    "error_count",
    "with_instagram_count",
    "without_instagram_count",
    "with_phone_count",
}
_ALLOWED_UPDATE_FIELDS = _ALLOWED_COUNTER_FIELDS | {
    "progress_percent",
    "current_step",
    "error_message",
}
_MAX_PER_PAGE = 200
_MAX_LOG_LIMIT = 500
_MAX_TEXT_LENGTH = 4000


class ScrapingRepository:
    """Acesso de persistência à tabela ``scraping_jobs`` e seus logs."""

    def __init__(self, db_path: Optional[str | Path] = None) -> None:
        self.db_path = Path(db_path).expanduser() if db_path else None

    def _connect(self):
        return get_db_connection(self.db_path)

    # ------------------------------------------------------------------
    # Validação
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_id(value: Any, field: str = "job_id") -> int:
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
    def _clean_text(
        value: Any,
        *,
        field: str,
        required: bool = False,
        max_length: int = _MAX_TEXT_LENGTH,
    ) -> Optional[str]:
        if value is None:
            if required:
                raise ValidationError(f"O campo '{field}' é obrigatório.")
            return None
        if not isinstance(value, (str, int, float)):
            raise ValidationError(f"O campo '{field}' deve ser textual.")
        cleaned = str(value).strip()
        if required and not cleaned:
            raise ValidationError(f"O campo '{field}' é obrigatório.")
        if len(cleaned) > max_length:
            raise ValidationError(
                f"O campo '{field}' excede {max_length} caracteres."
            )
        return cleaned or ("" if required else None)

    @staticmethod
    def _validate_positive_int(
        value: Any,
        *,
        field: str,
        minimum: int = 1,
        maximum: Optional[int] = None,
    ) -> int:
        if isinstance(value, bool):
            raise ValidationError(f"'{field}' precisa ser um número inteiro.")
        try:
            parsed = int(value)
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                f"'{field}' precisa ser um número inteiro."
            ) from exc
        if parsed < minimum:
            raise ValidationError(
                f"'{field}' precisa ser maior ou igual a {minimum}."
            )
        if maximum is not None and parsed > maximum:
            raise ValidationError(
                f"'{field}' não pode ser maior que {maximum}."
            )
        return parsed

    @staticmethod
    def _serialize_config(config: Optional[Mapping[str, Any]]) -> str:
        if config is None:
            config = {}
        if not isinstance(config, Mapping):
            raise ValidationError("A configuração do job deve ser um objeto.")
        try:
            return json.dumps(
                dict(config),
                ensure_ascii=False,
                separators=(",", ":"),
            )
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                "A configuração do job contém valores não serializáveis."
            ) from exc

    @staticmethod
    def _decode_job(row: Optional[sqlite3.Row]) -> Optional[dict[str, Any]]:
        if row is None:
            return None
        result = dict(row)
        raw_config = result.get("config_json") or "{}"
        try:
            result["config"] = json.loads(raw_config)
        except (TypeError, json.JSONDecodeError):
            result["config"] = {}
        return result

    @staticmethod
    def _validate_transition(current: str, target: str) -> None:
        """Impede regressões e transições inválidas de estado."""
        transitions = {
            "pending": {"running", "cancelled", "failed"},
            "running": {
                "cancel_requested", "completed", "partial", "failed", "cancelled"
            },
            "cancel_requested": {"cancelled", "partial", "failed"},
            "completed": set(),
            "partial": set(),
            "failed": set(),
            "cancelled": set(),
        }
        if target not in VALID_JOB_STATUSES:
            raise ValidationError("Status do job inválido.")
        if current == target:
            return
        if target not in transitions.get(current, set()):
            raise ConflictError(
                f"Transição de estado não permitida: {current} -> {target}."
            )

    # ------------------------------------------------------------------
    # Criação e consulta
    # ------------------------------------------------------------------

    def create(
        self,
        *,
        campaign_id: int,
        niche: str,
        location: str,
        max_results: int = 100,
        config: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        """Cria um job pendente associado a uma campanha existente."""
        parsed_campaign_id = self._validate_positive_int(
            campaign_id, field="campaign_id"
        )
        cleaned_niche = self._clean_text(
            niche, field="niche", required=True, max_length=200
        )
        cleaned_location = self._clean_text(
            location, field="location", required=True, max_length=300
        )
        parsed_max_results = self._validate_positive_int(
            max_results,
            field="max_results",
            maximum=10000,
        )
        config_json = self._serialize_config(config)
        now = utc_now()

        try:
            with self._connect() as connection:
                campaign = connection.execute(
                    "SELECT id FROM campaigns WHERE id = ?",
                    (parsed_campaign_id,),
                ).fetchone()
                if campaign is None:
                    raise NotFoundError("Campanha não encontrada.")

                cursor = connection.execute(
                    """INSERT INTO scraping_jobs
                       (campaign_id, niche, location, max_results, status,
                        config_json, created_at)
                       VALUES (?, ?, ?, ?, 'pending', ?, ?)""",
                    (
                        parsed_campaign_id,
                        cleaned_niche,
                        cleaned_location,
                        parsed_max_results,
                        config_json,
                        now,
                    ),
                )
                row = connection.execute(
                    """SELECT j.*, c.name AS campaign_name
                       FROM scraping_jobs j
                       JOIN campaigns c ON c.id = j.campaign_id
                       WHERE j.id = ?""",
                    (cursor.lastrowid,),
                ).fetchone()
                return self._decode_job(row) or {}
        except sqlite3.IntegrityError as exc:
            raise ConflictError(f"Não foi possível criar o job: {exc}") from exc

    def get_by_id(self, job_id: int) -> Optional[dict[str, Any]]:
        parsed_id = self._validate_id(job_id)
        with self._connect() as connection:
            row = connection.execute(
                """SELECT j.*, c.name AS campaign_name
                   FROM scraping_jobs j
                   JOIN campaigns c ON c.id = j.campaign_id
                   WHERE j.id = ?""",
                (parsed_id,),
            ).fetchone()
            return self._decode_job(row)

    def list(
        self,
        *,
        campaign_id: Optional[int] = None,
        status: Optional[str] = None,
        page: int = 1,
        per_page: int = 20,
        sort: str = "created_at",
        order: str = "desc",
    ) -> dict[str, Any]:
        """Lista jobs com filtros, ordenação permitida e paginação."""
        parsed_page = self._validate_positive_int(page, field="page")
        parsed_per_page = self._validate_positive_int(
            per_page, field="per_page", maximum=_MAX_PER_PAGE
        )
        if sort not in _ALLOWED_SORT_FIELDS:
            raise ValidationError("Campo de ordenação de jobs inválido.")
        normalized_order = str(order).lower().strip()
        if normalized_order not in {"asc", "desc"}:
            raise ValidationError("A ordenação deve ser 'asc' ou 'desc'.")

        where_parts: list[str] = []
        params: list[Any] = []
        if campaign_id is not None:
            parsed_campaign_id = self._validate_positive_int(
                campaign_id, field="campaign_id"
            )
            where_parts.append("j.campaign_id = ?")
            params.append(parsed_campaign_id)
        if status is not None:
            normalized_status = str(status).strip().lower()
            if normalized_status not in VALID_JOB_STATUSES:
                raise ValidationError("Status do job inválido.")
            where_parts.append("j.status = ?")
            params.append(normalized_status)

        where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
        offset = (parsed_page - 1) * parsed_per_page

        with self._connect() as connection:
            total = connection.execute(
                f"SELECT COUNT(*) AS total FROM scraping_jobs j {where_sql}",
                params,
            ).fetchone()["total"]
            rows = connection.execute(
                f"""SELECT j.*, c.name AS campaign_name
                    FROM scraping_jobs j
                    JOIN campaigns c ON c.id = j.campaign_id
                    {where_sql}
                    ORDER BY {_ALLOWED_SORT_FIELDS[sort]} {normalized_order.upper()}, j.id DESC
                    LIMIT ? OFFSET ?""",
                [*params, parsed_per_page, offset],
            ).fetchall()

        total_pages = (total + parsed_per_page - 1) // parsed_per_page
        return {
            "items": [self._decode_job(row) for row in rows],
            "pagination": {
                "page": parsed_page,
                "per_page": parsed_per_page,
                "total": total,
                "pages": total_pages,
            },
        }

    # ------------------------------------------------------------------
    # Fila local: reivindicação atômica
    # ------------------------------------------------------------------

    def claim_next_pending(self) -> Optional[dict[str, Any]]:
        """Reivindica atomicamente o próximo job pendente.

        BEGIN IMMEDIATE serializa a reivindicação entre processos/conexões.
        O worker só recebe um job depois de o status mudar para ``running``.
        """
        now = utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """SELECT id
                   FROM scraping_jobs
                   WHERE status = 'pending'
                   ORDER BY created_at ASC, id ASC
                   LIMIT 1"""
            ).fetchone()
            if row is None:
                return None

            job_id = int(row["id"])
            cursor = connection.execute(
                """UPDATE scraping_jobs
                   SET status = 'running', started_at = ?,
                       current_step = 'Inicializando coleta'
                   WHERE id = ? AND status = 'pending'""",
                (now, job_id),
            )
            if cursor.rowcount != 1:
                return None

            claimed = connection.execute(
                """SELECT j.*, c.name AS campaign_name
                   FROM scraping_jobs j
                   JOIN campaigns c ON c.id = j.campaign_id
                   WHERE j.id = ?""",
                (job_id,),
            ).fetchone()
            return self._decode_job(claimed)

    # ------------------------------------------------------------------
    # Atualização de estado e progresso
    # ------------------------------------------------------------------

    def update_progress(
        self,
        job_id: int,
        *,
        processed_count: Optional[int] = None,
        inserted_count: Optional[int] = None,
        duplicate_count: Optional[int] = None,
        updated_count: Optional[int] = None,
        error_count: Optional[int] = None,
        with_instagram_count: Optional[int] = None,
        without_instagram_count: Optional[int] = None,
        with_phone_count: Optional[int] = None,
        progress_percent: Optional[float] = None,
        current_step: Optional[str] = None,
    ) -> dict[str, Any]:
        """Atualiza contadores e progresso sem alterar o status do job."""
        parsed_id = self._validate_id(job_id)
        updates: dict[str, Any] = {}
        supplied = {
            "processed_count": processed_count,
            "inserted_count": inserted_count,
            "duplicate_count": duplicate_count,
            "updated_count": updated_count,
            "error_count": error_count,
            "with_instagram_count": with_instagram_count,
            "without_instagram_count": without_instagram_count,
            "with_phone_count": with_phone_count,
        }
        for field, value in supplied.items():
            if value is None:
                continue
            updates[field] = self._validate_positive_int(
                value, field=field, minimum=0
            )

        if progress_percent is not None:
            try:
                parsed_progress = float(progress_percent)
            except (TypeError, ValueError) as exc:
                raise ValidationError("progress_percent deve ser numérico.") from exc
            if parsed_progress < 0 or parsed_progress > 100:
                raise ValidationError("progress_percent deve estar entre 0 e 100.")
            updates["progress_percent"] = parsed_progress

        if current_step is not None:
            updates["current_step"] = self._clean_text(
                current_step,
                field="current_step",
                max_length=500,
            )

        if not updates:
            raise ValidationError("Informe ao menos um campo de progresso.")

        assignments = ", ".join(f"{field} = ?" for field in updates)
        values = list(updates.values())
        with self._connect() as connection:
            row = connection.execute(
                "SELECT status FROM scraping_jobs WHERE id = ?", (parsed_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError("Job de scraping não encontrado.")
            if row["status"] not in {"running", "cancel_requested"}:
                raise ConflictError(
                    "Só é possível atualizar o progresso de um job em execução."
                )
            connection.execute(
                f"UPDATE scraping_jobs SET {assignments} WHERE id = ?",
                [*values, parsed_id],
            )
            updated = connection.execute(
                "SELECT * FROM scraping_jobs WHERE id = ?", (parsed_id,)
            ).fetchone()
            return self._decode_job(updated) or {}

    def update_fields(
        self,
        job_id: int,
        fields: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Atualiza campos permitidos; mudanças de status são validadas."""
        parsed_id = self._validate_id(job_id)
        if not isinstance(fields, Mapping) or not fields:
            raise ValidationError("Informe os campos que deseja atualizar.")
        unknown = set(fields) - (_ALLOWED_UPDATE_FIELDS | {"status"})
        if unknown:
            raise ValidationError(
                "Campos não permitidos: " + ", ".join(sorted(unknown))
            )

        updates = dict(fields)
        if "status" in updates:
            target_status = str(updates["status"]).strip().lower()
            if target_status not in VALID_JOB_STATUSES:
                raise ValidationError("Status do job inválido.")
        else:
            target_status = None

        for field in _ALLOWED_COUNTER_FIELDS:
            if field in updates:
                updates[field] = self._validate_positive_int(
                    updates[field], field=field, minimum=0
                )

        if "progress_percent" in updates:
            try:
                progress = float(updates["progress_percent"])
            except (TypeError, ValueError) as exc:
                raise ValidationError("progress_percent deve ser numérico.") from exc
            if not 0 <= progress <= 100:
                raise ValidationError("progress_percent deve estar entre 0 e 100.")
            updates["progress_percent"] = progress

        for field in ("current_step", "error_message"):
            if field in updates:
                updates[field] = self._clean_text(
                    updates[field], field=field,
                    max_length=1000 if field == "current_step" else _MAX_TEXT_LENGTH,
                )

        with self._connect() as connection:
            row = connection.execute(
                "SELECT status FROM scraping_jobs WHERE id = ?", (parsed_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError("Job de scraping não encontrado.")
            if target_status is not None:
                self._validate_transition(row["status"], target_status)

            if target_status in _TERMINAL_STATUSES:
                updates.setdefault("finished_at", utc_now())
                if target_status == "completed":
                    updates.setdefault("progress_percent", 100.0)
            assignments = ", ".join(f"{field} = ?" for field in updates)
            if not assignments:
                raise ValidationError("Nenhum campo válido para atualização.")
            connection.execute(
                f"UPDATE scraping_jobs SET {assignments} WHERE id = ?",
                [*updates.values(), parsed_id],
            )
            updated = connection.execute(
                "SELECT * FROM scraping_jobs WHERE id = ?", (parsed_id,)
            ).fetchone()
            return self._decode_job(updated) or {}

    def finish(
        self,
        job_id: int,
        *,
        status: str = "completed",
        error_message: Optional[str] = None,
        current_step: Optional[str] = None,
    ) -> dict[str, Any]:
        """Finaliza um job em estado terminal permitido."""
        normalized_status = str(status).strip().lower()
        if normalized_status not in _TERMINAL_STATUSES:
            raise ValidationError(
                "A finalização exige status completed, partial, failed ou cancelled."
            )
        fields: dict[str, Any] = {
            "status": normalized_status,
            "current_step": current_step or {
                "completed": "Coleta concluída",
                "partial": "Coleta concluída parcialmente",
                "failed": "Coleta interrompida por erro",
                "cancelled": "Coleta cancelada",
            }[normalized_status],
        }
        if error_message is not None:
            fields["error_message"] = error_message
        return self.update_fields(job_id, fields)

    def request_cancel(self, job_id: int) -> dict[str, Any]:
        """Solicita cancelamento; jobs ainda pendentes são cancelados já."""
        parsed_id = self._validate_id(job_id)
        with self._connect() as connection:
            row = connection.execute(
                "SELECT status FROM scraping_jobs WHERE id = ?", (parsed_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError("Job de scraping não encontrado.")
            current = row["status"]
            if current == "pending":
                connection.execute(
                    """UPDATE scraping_jobs
                       SET status = 'cancelled', finished_at = ?,
                           current_step = 'Cancelado antes do início'
                       WHERE id = ?""",
                    (utc_now(), parsed_id),
                )
            elif current == "running":
                connection.execute(
                    """UPDATE scraping_jobs
                       SET status = 'cancel_requested',
                           current_step = 'Cancelamento solicitado'
                       WHERE id = ?""",
                    (parsed_id,),
                )
            elif current == "cancel_requested":
                pass  # Idempotente: solicitação já registrada.
            else:
                raise ConflictError(
                    f"Não é possível cancelar um job com status '{current}'."
                )
            updated = connection.execute(
                "SELECT * FROM scraping_jobs WHERE id = ?", (parsed_id,)
            ).fetchone()
            return self._decode_job(updated) or {}

    def is_cancel_requested(self, job_id: int) -> bool:
        parsed_id = self._validate_id(job_id)
        with self._connect() as connection:
            row = connection.execute(
                "SELECT status FROM scraping_jobs WHERE id = ?", (parsed_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError("Job de scraping não encontrado.")
            return row["status"] in {"cancel_requested", "cancelled"}

    # ------------------------------------------------------------------
    # Logs
    # ------------------------------------------------------------------

    def add_log(
        self,
        job_id: int,
        message: str,
        *,
        level: str = "INFO",
    ) -> dict[str, Any]:
        parsed_id = self._validate_id(job_id)
        cleaned_message = self._clean_text(
            message, field="message", required=True, max_length=_MAX_TEXT_LENGTH
        )
        normalized_level = str(level).strip().upper()
        if normalized_level not in _ALLOWED_LOG_LEVELS:
            raise ValidationError(
                "Nível de log inválido. Utilize DEBUG, INFO, WARNING ou ERROR."
            )

        with self._connect() as connection:
            exists = connection.execute(
                "SELECT id FROM scraping_jobs WHERE id = ?", (parsed_id,)
            ).fetchone()
            if exists is None:
                raise NotFoundError("Job de scraping não encontrado.")
            cursor = connection.execute(
                """INSERT INTO scraping_job_logs
                   (job_id, level, message, created_at)
                   VALUES (?, ?, ?, ?)""",
                (parsed_id, normalized_level, cleaned_message, utc_now()),
            )
            row = connection.execute(
                "SELECT * FROM scraping_job_logs WHERE id = ?",
                (cursor.lastrowid,),
            ).fetchone()
            return dict(row)

    def list_logs(
        self,
        job_id: int,
        *,
        after_id: int = 0,
        limit: int = 100,
        level: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        parsed_id = self._validate_id(job_id)
        parsed_after = self._validate_positive_int(
            after_id, field="after_id", minimum=0
        )
        parsed_limit = self._validate_positive_int(
            limit, field="limit", maximum=_MAX_LOG_LIMIT
        )
        where = ["job_id = ?", "id > ?"]
        params: list[Any] = [parsed_id, parsed_after]
        if level is not None:
            normalized_level = str(level).strip().upper()
            if normalized_level not in _ALLOWED_LOG_LEVELS:
                raise ValidationError("Nível de log inválido.")
            where.append("level = ?")
            params.append(normalized_level)

        with self._connect() as connection:
            exists = connection.execute(
                "SELECT id FROM scraping_jobs WHERE id = ?", (parsed_id,)
            ).fetchone()
            if exists is None:
                raise NotFoundError("Job de scraping não encontrado.")
            rows = connection.execute(
                f"""SELECT * FROM scraping_job_logs
                    WHERE {' AND '.join(where)}
                    ORDER BY id ASC LIMIT ?""",
                [*params, parsed_limit],
            ).fetchall()
            return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Reexecução e recuperação após encerramento inesperado
    # ------------------------------------------------------------------

    def retry(self, job_id: int) -> dict[str, Any]:
        """Cria um novo job a partir dos parâmetros do job anterior.

        A relação com o job original é registrada em config.retry_of_job_id,
        pois o esquema atual não possui uma coluna dedicada a essa relação.
        """
        parsed_id = self._validate_id(job_id)
        with self._connect() as connection:
            original = connection.execute(
                "SELECT * FROM scraping_jobs WHERE id = ?", (parsed_id,)
            ).fetchone()
            if original is None:
                raise NotFoundError("Job de scraping não encontrado.")
            original_data = dict(original)
            if original_data["status"] not in {"failed", "partial"}:
                raise ConflictError(
                    "Somente jobs com falha ou conclusão parcial podem ser repetidos."
                )
            try:
                config = json.loads(original_data.get("config_json") or "{}")
            except json.JSONDecodeError:
                config = {}
            if not isinstance(config, dict):
                config = {}
            config["retry_of_job_id"] = parsed_id
            config_json = self._serialize_config(config)
            cursor = connection.execute(
                """INSERT INTO scraping_jobs
                   (campaign_id, niche, location, max_results, status,
                    config_json, created_at)
                   VALUES (?, ?, ?, ?, 'pending', ?, ?)""",
                (
                    original_data["campaign_id"],
                    original_data["niche"],
                    original_data["location"],
                    original_data["max_results"],
                    config_json,
                    utc_now(),
                ),
            )
            new_row = connection.execute(
                """SELECT j.*, c.name AS campaign_name
                   FROM scraping_jobs j
                   JOIN campaigns c ON c.id = j.campaign_id
                   WHERE j.id = ?""",
                (cursor.lastrowid,),
            ).fetchone()
            return self._decode_job(new_row) or {}

    def recover_interrupted_jobs(self) -> dict[str, int]:
        """Marca jobs ativos encontrados durante a inicialização como interrompidos.

        IMPORTANTE: chamar somente quando a aplicação confirmou que não existe
        outro worker ativo. Jobs com resultados parciais recebem status
        ``partial``; jobs sem qualquer item processado recebem ``failed``.
        Solicitações de cancelamento pendentes viram ``cancelled``.
        """
        now = utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            running_rows = connection.execute(
                """SELECT id, processed_count
                   FROM scraping_jobs WHERE status = 'running'"""
            ).fetchall()
            recovered_running = 0
            recovered_cancelled = 0

            for row in running_rows:
                target = "partial" if int(row["processed_count"] or 0) > 0 else "failed"
                message = "Worker encerrou inesperadamente durante a coleta."
                connection.execute(
                    """UPDATE scraping_jobs
                       SET status = ?, finished_at = ?, error_message = ?,
                           current_step = 'Execução interrompida'
                       WHERE id = ? AND status = 'running'""",
                    (target, now, message, int(row["id"])),
                )
                recovered_running += 1

            cancelled_cursor = connection.execute(
                """UPDATE scraping_jobs
                   SET status = 'cancelled', finished_at = ?,
                       current_step = 'Cancelado após reinicialização'
                   WHERE status = 'cancel_requested'""",
                (now,),
            )
            recovered_cancelled = cancelled_cursor.rowcount

            return {
                "running_recovered": recovered_running,
                "cancelled_recovered": recovered_cancelled,
            }


# Alias semântico para chamadas que prefiram o nome do recurso.
ScrapingJobRepository = ScrapingRepository

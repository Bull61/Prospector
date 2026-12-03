"""Orquestração de regras de negócio para coletas do ProspectorLocal v2.

Este serviço coordena campanhas, jobs persistidos, normalização, deduplicação,
contabilização e logs. Ele não inicia o Playwright nem mantém threads: a
execução do navegador pertence ao worker e ao cliente Playwright.

Responsabilidades:
- validar e criar jobs vinculados a campanhas ativas;
- consultar jobs, progresso e logs;
- solicitar cancelamento e criar retentativas;
- processar cada estabelecimento retornado pelo scraper;
- atualizar contadores persistidos após cada candidato;
- concluir jobs como completed, partial, failed ou cancelled.

Exemplo:
    service = ScrapingService()
    job = service.create_job(
        campaign_id=1,
        niche="Clínicas de estética",
        location="Brasília - DF",
        max_results=100,
    )

    # O worker chama process_candidate() para cada resultado do Playwright.
    outcome = service.process_candidate(job["id"], scraped_business)
    service.finalize_job(job["id"])

O banco deve ter sido inicializado pela aplicação por meio de
``src.database.init_db()`` antes da criação do serviço.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

try:
    from config import MAX_SCRAPING_RESULTS, logger
except ImportError:  # Permite execução com src/ diretamente no PYTHONPATH.
    import logging

    MAX_SCRAPING_RESULTS = 100
    logger = logging.getLogger("ProspectorLocal.scraping")

try:
    from src.database import ConflictError, NotFoundError, ValidationError
    from src.repositories.campaign_repository import CampaignRepository
    from src.repositories.scraping_repository import ScrapingRepository
    from src.services.deduplication_service import DeduplicationService
    from src.validators.normalization import normalize_instagram, normalize_phone
except ImportError:  # Compatibilidade com execução tendo src/ no sys.path.
    from database import ConflictError, NotFoundError, ValidationError  # type: ignore
    from repositories.campaign_repository import CampaignRepository  # type: ignore
    from repositories.scraping_repository import ScrapingRepository  # type: ignore
    from services.deduplication_service import DeduplicationService  # type: ignore
    from validators.normalization import normalize_instagram, normalize_phone  # type: ignore


_MAX_RESULTS = 10_000
_MAX_NICHE_LENGTH = 200
_MAX_LOCATION_LENGTH = 300
_MAX_CANDIDATE_NAME_LENGTH = 160
_TERMINAL_STATUSES = {"completed", "partial", "failed", "cancelled"}
_ACTIVE_STATUSES = {"pending", "running", "cancel_requested"}
_ALLOWED_JOB_OPTIONS = {
    "require_instagram",
    "include_without_phone",
    "search_strategy",
    "source",
}
_ALLOWED_SEARCH_STRATEGIES = {"balanced", "instagram_priority"}
_ALLOWED_SOURCES = {"google_maps", "import", "csv"}


class ScrapingService:
    """Aplica regras de negócio aos jobs e resultados de scraping.

    Repositórios e serviços podem ser injetados para testes. Quando ``db_path``
    é informado, as dependências padrão utilizam o mesmo arquivo SQLite.
    """

    def __init__(
        self,
        repository: Optional[ScrapingRepository] = None,
        campaign_repository: Optional[CampaignRepository] = None,
        deduplication_service: Optional[DeduplicationService] = None,
        db_path: Optional[str | Path] = None,
    ) -> None:
        supplied = [
            repository is not None,
            campaign_repository is not None,
            deduplication_service is not None,
        ]
        if db_path is not None and any(supplied):
            raise ValueError(
                "Informe db_path ou injete as dependências, não ambos."
            )

        self.repository = repository or ScrapingRepository(db_path=db_path)
        self.campaign_repository = campaign_repository or CampaignRepository(
            db_path=db_path
        )
        self.deduplication_service = deduplication_service or DeduplicationService(
            db_path=db_path
        )

    # ------------------------------------------------------------------
    # Validação
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_id(value: Any, *, field: str) -> int:
        if isinstance(value, bool):
            raise ValidationError(f"{field} deve ser um inteiro positivo.")
        try:
            parsed = int(value)
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                f"{field} deve ser um inteiro positivo."
            ) from exc
        if parsed <= 0:
            raise ValidationError(f"{field} deve ser um inteiro positivo.")
        return parsed

    @staticmethod
    def _required_text(
        value: Any,
        *,
        field: str,
        max_length: int,
    ) -> str:
        if not isinstance(value, str):
            raise ValidationError(f"O campo '{field}' deve ser textual.")
        cleaned = " ".join(value.split()).strip()
        if not cleaned:
            raise ValidationError(f"O campo '{field}' é obrigatório.")
        if len(cleaned) > max_length:
            raise ValidationError(
                f"O campo '{field}' deve ter no máximo {max_length} caracteres."
            )
        return cleaned

    @staticmethod
    def _validate_bool(value: Any, *, field: str, default: bool) -> bool:
        if value is None:
            return default
        if not isinstance(value, bool):
            raise ValidationError(f"O campo '{field}' deve ser booleano.")
        return value

    @staticmethod
    def _validate_max_results(value: Any) -> int:
        if value is None:
            value = MAX_SCRAPING_RESULTS
        if isinstance(value, bool):
            raise ValidationError("max_results deve ser um número inteiro.")
        try:
            parsed = int(value)
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                "max_results deve ser um número inteiro."
            ) from exc
        if not 1 <= parsed <= _MAX_RESULTS:
            raise ValidationError(
                f"max_results deve estar entre 1 e {_MAX_RESULTS}."
            )
        return parsed

    @staticmethod
    def _validate_options(
        options: Optional[Mapping[str, Any]],
        *,
        require_instagram: Optional[bool],
        include_without_phone: Optional[bool],
        search_strategy: Optional[str],
        source: Optional[str],
    ) -> dict[str, Any]:
        if options is not None and not isinstance(options, Mapping):
            raise ValidationError("config deve ser enviado como um objeto.")

        supplied = dict(options or {})
        unknown = set(supplied) - _ALLOWED_JOB_OPTIONS
        if unknown:
            raise ValidationError(
                "Opções de coleta não permitidas: "
                + ", ".join(sorted(str(item) for item in unknown))
            )

        if require_instagram is not None:
            supplied["require_instagram"] = require_instagram
        if include_without_phone is not None:
            supplied["include_without_phone"] = include_without_phone
        if search_strategy is not None:
            supplied["search_strategy"] = search_strategy
        if source is not None:
            supplied["source"] = source

        normalized = {
            "require_instagram": ScrapingService._validate_bool(
                supplied.get("require_instagram"),
                field="require_instagram",
                default=False,
            ),
            "include_without_phone": ScrapingService._validate_bool(
                supplied.get("include_without_phone"),
                field="include_without_phone",
                default=True,
            ),
            "search_strategy": supplied.get("search_strategy", "balanced"),
            "source": supplied.get("source", "google_maps"),
        }

        if normalized["search_strategy"] not in _ALLOWED_SEARCH_STRATEGIES:
            raise ValidationError(
                "search_strategy deve ser 'balanced' ou 'instagram_priority'."
            )
        if normalized["source"] not in _ALLOWED_SOURCES:
            raise ValidationError(
                "source deve ser google_maps, import ou csv."
            )
        return normalized

    def _get_job_or_raise(self, job_id: Any) -> dict[str, Any]:
        parsed_id = self._validate_id(job_id, field="job_id")
        job = self.repository.get_by_id(parsed_id)
        if job is None:
            raise NotFoundError(f"Job de scraping {parsed_id} não encontrado.")
        return job

    # ------------------------------------------------------------------
    # Criação e consultas
    # ------------------------------------------------------------------

    def create_job(
        self,
        *,
        campaign_id: Any,
        niche: str,
        location: str,
        max_results: Optional[Any] = None,
        require_instagram: Optional[bool] = None,
        include_without_phone: Optional[bool] = None,
        search_strategy: Optional[str] = None,
        source: Optional[str] = None,
        config: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        """Valida os parâmetros e cria um job persistido em estado pending."""
        parsed_campaign_id = self._validate_id(
            campaign_id, field="campaign_id"
        )
        niche_value = self._required_text(
            niche, field="niche", max_length=_MAX_NICHE_LENGTH
        )
        location_value = self._required_text(
            location, field="location", max_length=_MAX_LOCATION_LENGTH
        )
        limit = self._validate_max_results(max_results)
        options = self._validate_options(
            config,
            require_instagram=require_instagram,
            include_without_phone=include_without_phone,
            search_strategy=search_strategy,
            source=source,
        )

        campaign = self.campaign_repository.get_by_id(parsed_campaign_id)
        if campaign is None:
            raise NotFoundError(f"Campanha {parsed_campaign_id} não encontrada.")
        if campaign.get("status") != "active":
            raise ConflictError(
                "Não é possível iniciar uma coleta em campanha arquivada. "
                "Restaure a campanha antes de continuar."
            )

        job = self.repository.create(
            campaign_id=parsed_campaign_id,
            niche=niche_value,
            location=location_value,
            max_results=limit,
            config=options,
        )
        self.repository.add_log(
            job["id"],
            f"Coleta criada para '{niche_value}' em '{location_value}'.",
            level="INFO",
        )
        logger.info("Job de scraping %s criado para a campanha %s.", job["id"], parsed_campaign_id)
        return job

    def get_job(self, job_id: Any) -> dict[str, Any]:
        """Retorna os dados de um job ou lança NotFoundError."""
        return self._get_job_or_raise(job_id)

    def list_jobs(
        self,
        *,
        campaign_id: Optional[Any] = None,
        status: Optional[str] = None,
        page: int = 1,
        per_page: int = 20,
        sort: str = "created_at",
        order: str = "desc",
    ) -> dict[str, Any]:
        """Lista jobs com filtros e paginação delegados ao repositório."""
        parsed_campaign_id = (
            self._validate_id(campaign_id, field="campaign_id")
            if campaign_id not in (None, "")
            else None
        )
        if status is not None:
            if not isinstance(status, str):
                raise ValidationError("status deve ser textual.")
            status = status.strip().lower()
        return self.repository.list(
            campaign_id=parsed_campaign_id,
            status=status,
            page=page,
            per_page=per_page,
            sort=sort,
            order=order,
        )

    def list_logs(
        self,
        job_id: Any,
        *,
        after_id: int = 0,
        limit: int = 100,
        level: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        parsed_id = self._validate_id(job_id, field="job_id")
        return self.repository.list_logs(
            parsed_id,
            after_id=after_id,
            limit=limit,
            level=level,
        )

    # ------------------------------------------------------------------
    # Controle do job
    # ------------------------------------------------------------------

    def request_cancel(self, job_id: Any) -> dict[str, Any]:
        """Solicita cancelamento imediato ou cooperativo do job."""
        parsed_id = self._validate_id(job_id, field="job_id")
        result = self.repository.request_cancel(parsed_id)
        self.repository.add_log(
            parsed_id,
            "Cancelamento solicitado pelo usuário.",
            level="WARNING",
        )
        return result

    def is_cancel_requested(self, job_id: Any) -> bool:
        parsed_id = self._validate_id(job_id, field="job_id")
        return self.repository.is_cancel_requested(parsed_id)

    def retry_job(self, job_id: Any) -> dict[str, Any]:
        """Cria uma nova execução com os parâmetros do job anterior."""
        parsed_id = self._validate_id(job_id, field="job_id")
        job = self.repository.retry(parsed_id)
        self.repository.add_log(
            job["id"],
            f"Nova execução criada a partir do job {parsed_id}.",
            level="INFO",
        )
        return job

    # ------------------------------------------------------------------
    # Processamento de resultados do scraper
    # ------------------------------------------------------------------

    @staticmethod
    def _raw_instagram_present(candidate: Mapping[str, Any]) -> bool:
        value = (
            candidate.get("instagram_url")
            or candidate.get("instagram_handle")
            or candidate.get("instagram")
            or candidate.get("instagram_link")
        )
        url, handle = normalize_instagram(value)
        return bool(url and handle)

    @staticmethod
    def _raw_phone_present(candidate: Mapping[str, Any]) -> bool:
        value = (
            candidate.get("phone_raw")
            or candidate.get("phone")
            or candidate.get("telefone")
            or candidate.get("phone_e164")
        )
        return bool(normalize_phone(value))

    def process_candidate(
        self,
        job_id: Any,
        candidate: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Normaliza, filtra, deduplica e contabiliza um resultado do scraper.

        A operação é idempotente no nível de identidade porque a gravação final
        é protegida pelo LeadRepository e pelos índices únicos do SQLite.
        O worker deve chamar este método serialmente para cada resultado.
        """
        parsed_job_id = self._validate_id(job_id, field="job_id")
        job = self._get_job_or_raise(parsed_job_id)

        if job["status"] == "cancel_requested" or job["status"] == "cancelled":
            return {
                "action": "cancelled",
                "persisted": False,
                "lead_id": None,
                "name": None,
            }
        if job["status"] != "running":
            raise ConflictError(
                "Só é possível processar resultados de um job em execução."
            )
        if not isinstance(candidate, Mapping):
            raise ValidationError("O resultado do scraper deve ser um objeto.")

        config = job.get("config") or {}
        require_instagram = bool(config.get("require_instagram", False))
        include_without_phone = bool(config.get("include_without_phone", True))
        source = config.get("source", "google_maps")

        # A normalização é feita antes do filtro para que os contadores reflitam
        # a qualidade dos dados efetivamente encontrados pela fonte.
        normalized = self.deduplication_service.normalize_candidate(
            candidate,
            campaign_id=job["campaign_id"],
            default_source=source,
        )
        has_instagram = bool(normalized.get("instagram_handle"))
        has_phone = bool(normalized.get("phone_e164"))
        name = str(normalized.get("name") or "Estabelecimento")
        max_results = int(job["max_results"])

        action_result: dict[str, Any]
        if require_instagram and not has_instagram:
            action_result = {
                "action": "filtered_no_instagram",
                "persisted": False,
                "duplicate": False,
                "enriched": False,
                "lead_id": None,
                "name": name,
            }
        elif not include_without_phone and not has_phone:
            action_result = {
                "action": "filtered_no_phone",
                "persisted": False,
                "duplicate": False,
                "enriched": False,
                "lead_id": None,
                "name": name,
            }
        else:
            action_result = self.deduplication_service.process_candidate(
                normalized,
                campaign_id=job["campaign_id"],
                default_source=source,
            )

        # Recarrega os contadores para não depender de estado apenas em memória.
        current = self._get_job_or_raise(parsed_job_id)
        processed = int(current.get("processed_count") or 0) + 1
        inserted = int(current.get("inserted_count") or 0)
        duplicates = int(current.get("duplicate_count") or 0)
        updated = int(current.get("updated_count") or 0)
        errors = int(current.get("error_count") or 0)
        with_instagram = int(current.get("with_instagram_count") or 0)
        without_instagram = int(current.get("without_instagram_count") or 0)
        with_phone = int(current.get("with_phone_count") or 0)

        action = action_result.get("action")
        if action == "inserted":
            inserted += 1
        elif action in {"duplicate", "enriched_duplicate"}:
            duplicates += 1
            if action == "enriched_duplicate":
                updated += 1
        elif action == "error":
            errors += 1

        if has_instagram:
            with_instagram += 1
        else:
            without_instagram += 1
        if has_phone:
            with_phone += 1

        progress = min(99.0, (processed / max_results) * 100.0)
        self.repository.update_progress(
            parsed_job_id,
            processed_count=processed,
            inserted_count=inserted,
            duplicate_count=duplicates,
            updated_count=updated,
            error_count=errors,
            with_instagram_count=with_instagram,
            without_instagram_count=without_instagram,
            with_phone_count=with_phone,
            progress_percent=progress,
            current_step=f"Processando estabelecimentos ({processed}/{max_results})",
        )

        if action == "error":
            level = "ERROR"
        elif action in {
            "duplicate",
            "enriched_duplicate",
            "review_required",
            "filtered_no_instagram",
            "filtered_no_phone",
        }:
            level = "WARNING"
        else:
            level = "INFO"

        log_message = f"{name[:_MAX_CANDIDATE_NAME_LENGTH]}: {action or 'processed'}."
        self.repository.add_log(parsed_job_id, log_message, level=level)

        return {
            **action_result,
            "job_id": parsed_job_id,
            "processed_count": processed,
            "progress_percent": progress,
            "has_instagram": has_instagram,
            "has_phone": has_phone,
        }

    def process_candidates(
        self,
        job_id: Any,
        candidates: Iterable[Mapping[str, Any]],
    ) -> dict[str, Any]:
        """Processa resultados até o limite configurado ou cancelamento.

        Este método não finaliza o job. O worker deve chamar
        ``finalize_job()`` depois de concluir a navegação e fechar o navegador.
        """
        parsed_job_id = self._validate_id(job_id, field="job_id")
        job = self._get_job_or_raise(parsed_job_id)
        max_results = int(job["max_results"])
        summary: dict[str, Any] = {
            "processed": 0,
            "inserted": 0,
            "duplicates": 0,
            "enriched": 0,
            "filtered": 0,
            "review_required": 0,
            "errors": 0,
            "cancelled": False,
            "items": [],
        }

        already_processed = int(job.get("processed_count") or 0)
        remaining = max(0, max_results - already_processed)
        for index, candidate in enumerate(candidates):
            if index >= remaining:
                break
            if self.is_cancel_requested(parsed_job_id):
                summary["cancelled"] = True
                break

            try:
                outcome = self.process_candidate(parsed_job_id, candidate)
            except (ValidationError, NotFoundError, ConflictError) as exc:
                # Erros de domínio por candidato não interrompem toda a coleta.
                current = self._get_job_or_raise(parsed_job_id)
                processed = int(current.get("processed_count") or 0) + 1
                errors = int(current.get("error_count") or 0) + 1
                progress = min(99.0, (processed / max_results) * 100.0)
                self.repository.update_progress(
                    parsed_job_id,
                    processed_count=processed,
                    error_count=errors,
                    progress_percent=progress,
                    current_step=f"Processando estabelecimentos ({processed}/{max_results})",
                )
                self.repository.add_log(
                    parsed_job_id,
                    f"Resultado {index + 1} ignorado: {str(exc)[:500]}",
                    level="WARNING",
                )
                outcome = {
                    "action": "error",
                    "persisted": False,
                    "lead_id": None,
                    "error": str(exc),
                }

            action = outcome.get("action")
            if action == "cancelled":
                # A solicitação pode chegar entre a verificação do loop e o
                # processamento individual. Nesse caso, nenhum item foi
                # efetivamente processado e os contadores locais não avançam.
                summary["cancelled"] = True
                break

            summary["processed"] += 1
            if action == "inserted":
                summary["inserted"] += 1
            elif action in {"duplicate", "enriched_duplicate"}:
                summary["duplicates"] += 1
                if action == "enriched_duplicate":
                    summary["enriched"] += 1
            elif action in {"filtered_no_instagram", "filtered_no_phone"}:
                summary["filtered"] += 1
            elif action == "review_required":
                summary["review_required"] += 1
            elif action == "error":
                summary["errors"] += 1

            summary["items"].append(outcome)

        return summary

    # ------------------------------------------------------------------
    # Encerramento
    # ------------------------------------------------------------------

    def finalize_job(
        self,
        job_id: Any,
        *,
        error_message: Optional[str] = None,
    ) -> dict[str, Any]:
        """Finaliza o job conforme cancelamento, falhas e resultados válidos."""
        parsed_id = self._validate_id(job_id, field="job_id")
        job = self._get_job_or_raise(parsed_id)
        current_status = job["status"]

        if current_status in _TERMINAL_STATUSES:
            return job
        if current_status == "pending":
            raise ConflictError(
                "Um job pendente não pode ser finalizado pelo worker."
            )

        processed = int(job.get("processed_count") or 0)
        errors = int(job.get("error_count") or 0)

        if current_status == "cancel_requested":
            target_status = "cancelled"
        elif error_message:
            target_status = "partial" if processed > 0 else "failed"
        elif errors > 0:
            target_status = "partial"
        else:
            target_status = "completed"

        if target_status != "cancelled":
            # 100% indica que a execução foi encerrada; não significa que todos
            # os negócios existentes na fonte externa foram encontrados.
            self.repository.update_fields(
                parsed_id,
                {
                    "progress_percent": 100.0,
                    "current_step": "Finalizando coleta",
                },
            )

        final_job = self.repository.finish(
            parsed_id,
            status=target_status,
            error_message=error_message,
        )
        level = "ERROR" if target_status == "failed" else (
            "WARNING" if target_status in {"partial", "cancelled"} else "INFO"
        )
        self.repository.add_log(
            parsed_id,
            f"Coleta finalizada com status '{target_status}'.",
            level=level,
        )
        logger.info("Job de scraping %s finalizado como %s.", parsed_id, target_status)
        return final_job

    def fail_job(self, job_id: Any, error_message: str) -> dict[str, Any]:
        """Registra falha inesperada e preserva resultados já persistidos."""
        if not isinstance(error_message, str) or not error_message.strip():
            error_message = "Falha inesperada durante a coleta."
        return self.finalize_job(
            job_id,
            error_message=error_message.strip()[:4000],
        )


__all__ = ["ScrapingService"]

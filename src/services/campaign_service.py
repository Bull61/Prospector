"""Regras de negócio para campanhas do ProspectorLocal v2.

Este módulo fica entre as rotas Flask e o CampaignRepository. Ele não executa
SQL diretamente e não inicializa o banco: a aplicação deve executar
``src.database.init_db()`` durante a inicialização.

Responsabilidades:
- validar e normalizar os dados recebidos pelas rotas;
- oferecer operações de criação, consulta, listagem e atualização;
- controlar arquivamento e restauração;
- impedir exclusão enquanto a campanha possuir jobs ativos;
- devolver erros de domínio previsíveis para a camada HTTP.

Exemplo:
    service = CampaignService()
    campaign = service.create({
        "name": "Clinicas_Brasilia",
        "niche": "Clínicas de estética",
        "location": "Brasília - DF",
    })
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Optional

try:
    from src.database import ConflictError, NotFoundError, ValidationError
    from src.repositories.campaign_repository import CampaignRepository
except ImportError:  # Compatibilidade com execução tendo src/ no sys.path.
    from database import ConflictError, NotFoundError, ValidationError  # type: ignore
    from repositories.campaign_repository import CampaignRepository  # type: ignore


_ALLOWED_CREATE_FIELDS = {"name", "niche", "location", "description"}
_ALLOWED_UPDATE_FIELDS = {"name", "niche", "location", "description"}
_MAX_LENGTHS = {
    "name": 120,
    "niche": 120,
    "location": 200,
    "description": 2_000,
}
_ALLOWED_STATUSES = {"active", "archived"}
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
_ACTIVE_JOB_STATUSES = {"pending", "running", "cancel_requested"}


class CampaignService:
    """Executa regras de negócio relacionadas a campanhas.

    Args:
        repository: Repositório opcional. O parâmetro facilita testes e
            permite injetar uma instância configurada para um banco temporário.
        db_path: Caminho opcional do SQLite, encaminhado ao repositório padrão.
    """

    def __init__(
        self,
        repository: Optional[CampaignRepository] = None,
        db_path: Optional[str | Path] = None,
    ) -> None:
        if repository is not None and db_path is not None:
            raise ValueError("Informe repository ou db_path, não ambos.")
        self.repository = repository or CampaignRepository(db_path=db_path)

    # ------------------------------------------------------------------
    # Validação de entrada
    # ------------------------------------------------------------------

    @staticmethod
    def _require_mapping(data: Any, *, label: str = "Os dados") -> Mapping[str, Any]:
        if not isinstance(data, Mapping):
            raise ValidationError(f"{label} devem ser enviados como um objeto.")
        return data

    @staticmethod
    def _clean_text(
        value: Any,
        *,
        field: str,
        required: bool = False,
        nullable: bool = False,
    ) -> Optional[str]:
        if value is None:
            if required:
                raise ValidationError(f"O campo '{field}' é obrigatório.")
            return None if nullable else ""

        if not isinstance(value, str):
            raise ValidationError(f"O campo '{field}' deve ser textual.")

        # Remove espaços nas extremidades e caracteres de controle, mantendo
        # quebras de linha apenas em descrição.
        cleaned = value.strip()
        if field != "description":
            cleaned = " ".join(cleaned.split())
        else:
            cleaned = "\n".join(line.rstrip() for line in cleaned.splitlines()).strip()

        if required and not cleaned:
            raise ValidationError(f"O campo '{field}' é obrigatório.")
        if not cleaned and nullable:
            return None

        max_length = _MAX_LENGTHS.get(field)
        if max_length is not None and len(cleaned) > max_length:
            raise ValidationError(
                f"O campo '{field}' deve ter no máximo {max_length} caracteres."
            )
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
            raise ValidationError("Identificador de campanha deve ser maior que zero.")
        return parsed

    @staticmethod
    def _validate_unknown_fields(
        data: Mapping[str, Any],
        allowed_fields: set[str],
    ) -> None:
        unknown = set(data.keys()) - allowed_fields
        if unknown:
            invalid = ", ".join(sorted(str(field) for field in unknown))
            if "status" in unknown:
                raise ValidationError(
                    "O status não pode ser alterado diretamente. "
                    "Utilize as operações de arquivamento ou restauração."
                )
            raise ValidationError(f"Campos não permitidos: {invalid}.")

    def _get_or_raise(self, campaign_id: Any) -> dict[str, Any]:
        parsed_id = self._validate_id(campaign_id)
        campaign = self.repository.get_by_id(parsed_id)
        if campaign is None:
            raise NotFoundError(f"Campanha {parsed_id} não encontrada.")
        return campaign

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------

    def create(self, data: Mapping[str, Any]) -> dict[str, Any]:
        """Valida e cria uma campanha.

        ``name`` é obrigatório. ``niche`` e ``location`` podem ficar vazios
        para permitir campanhas organizacionais que não estejam vinculadas a
        uma busca imediata.
        """
        payload = self._require_mapping(data, label="Os dados da campanha")
        self._validate_unknown_fields(payload, _ALLOWED_CREATE_FIELDS)

        normalized = {
            "name": self._clean_text(
                payload.get("name"), field="name", required=True
            ),
            "niche": self._clean_text(payload.get("niche", ""), field="niche") or "",
            "location": self._clean_text(
                payload.get("location", ""), field="location"
            ) or "",
            "description": self._clean_text(
                payload.get("description"),
                field="description",
                nullable=True,
            ),
        }
        return self.repository.create(normalized)

    def get(self, campaign_id: Any) -> dict[str, Any]:
        """Retorna uma campanha ou lança NotFoundError."""
        return self._get_or_raise(campaign_id)

    def list(
        self,
        *,
        status: Optional[str] = "active",
        search: Optional[str] = None,
        page: int = 1,
        per_page: int = 20,
        sort_by: str = "created_at",
        sort_order: str = "desc",
    ) -> dict[str, Any]:
        """Lista campanhas com validação dos filtros e parâmetros de página."""
        if status is not None and status not in _ALLOWED_STATUSES:
            raise ValidationError("Status de campanha inválido.")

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
        if sort_by not in _ALLOWED_SORT_FIELDS:
            raise ValidationError("Campo de ordenação não permitido.")
        if not isinstance(sort_order, str) or sort_order.lower().strip() not in {
            "asc",
            "desc",
        }:
            raise ValidationError("sort_order deve ser 'asc' ou 'desc'.")

        if search is not None:
            if not isinstance(search, str):
                raise ValidationError("O termo de pesquisa deve ser textual.")
            search = search.strip()
            if len(search) > 200:
                raise ValidationError("A pesquisa deve ter no máximo 200 caracteres.")
            search = search or None

        return self.repository.list(
            status=status,
            search=search,
            page=page,
            per_page=per_page,
            sort_by=sort_by,
            sort_order=sort_order,
        )

    def update(
        self,
        campaign_id: Any,
        fields: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Atualiza os campos editáveis de uma campanha existente."""
        parsed_id = self._validate_id(campaign_id)
        payload = self._require_mapping(fields, label="Os campos de atualização")
        self._validate_unknown_fields(payload, _ALLOWED_UPDATE_FIELDS)
        if not payload:
            raise ValidationError("Informe ao menos um campo para atualização.")

        # Verifica a existência antes de executar a operação de escrita.
        self._get_or_raise(parsed_id)

        normalized: dict[str, Any] = {}
        for field, value in payload.items():
            if field == "name":
                normalized[field] = self._clean_text(
                    value, field=field, required=True
                )
            elif field == "description":
                normalized[field] = self._clean_text(
                    value, field=field, nullable=True
                )
            else:
                normalized[field] = self._clean_text(value, field=field) or ""

        updated = self.repository.update(parsed_id, normalized)
        if updated is None:
            # Proteção para o caso de o registro ter sido removido entre a
            # consulta de existência e a atualização.
            raise NotFoundError(f"Campanha {parsed_id} não encontrada.")
        return updated

    # ------------------------------------------------------------------
    # Ciclo de vida
    # ------------------------------------------------------------------

    def archive(self, campaign_id: Any) -> dict[str, Any]:
        """Arquiva uma campanha sem excluir seus leads ou histórico.

        Uma campanha com jobs pendentes/em execução não pode ser arquivada;
        o usuário deverá aguardar ou cancelar esses jobs primeiro.
        """
        campaign = self._get_or_raise(campaign_id)
        active_jobs = int(campaign.get("active_job_count") or 0)
        if active_jobs:
            raise ConflictError(
                "Não é possível arquivar a campanha enquanto houver "
                f"{active_jobs} coleta(s) pendente(s) ou em execução."
            )

        self.repository.archive(campaign["id"])
        archived = self.repository.get_by_id(campaign["id"])
        if archived is None:
            raise NotFoundError("A campanha deixou de existir durante o arquivamento.")
        return archived

    def restore(self, campaign_id: Any) -> dict[str, Any]:
        """Restaura uma campanha arquivada."""
        campaign = self._get_or_raise(campaign_id)
        self.repository.restore(campaign["id"])
        restored = self.repository.get_by_id(campaign["id"])
        if restored is None:
            raise NotFoundError("A campanha deixou de existir durante a restauração.")
        return restored

    def delete(self, campaign_id: Any) -> dict[str, int]:
        """Exclui a campanha e suas dependências se não houver job ativo.

        A confirmação explícita do usuário pertence à interface/rota. Este
        método garante a regra de negócio no servidor, mas não substitui uma
        confirmação HTTP ou visual.
        """
        campaign = self._get_or_raise(campaign_id)
        active_jobs = int(campaign.get("active_job_count") or 0)
        if active_jobs:
            raise ConflictError(
                "Não é possível excluir a campanha enquanto houver "
                f"{active_jobs} coleta(s) pendente(s) ou em execução."
            )

        deleted = self.repository.delete(campaign["id"])
        if deleted is None:
            raise NotFoundError(f"Campanha {campaign['id']} não encontrada.")

        return {
            "campaign_id": int(campaign["id"]),
            "deleted_leads": int(deleted.get("deleted_leads", 0)),
            "deleted_jobs": int(deleted.get("deleted_jobs", 0)),
            "deleted_templates": int(deleted.get("deleted_templates", 0)),
        }

    # ------------------------------------------------------------------
    # Compatibilidade de nomes explícitos para as rotas
    # ------------------------------------------------------------------

    def create_campaign(self, data: Mapping[str, Any]) -> dict[str, Any]:
        return self.create(data)

    def get_campaign(self, campaign_id: Any) -> dict[str, Any]:
        return self.get(campaign_id)

    def list_campaigns(self, **filters: Any) -> dict[str, Any]:
        return self.list(**filters)

    def update_campaign(
        self,
        campaign_id: Any,
        fields: Mapping[str, Any],
    ) -> dict[str, Any]:
        return self.update(campaign_id, fields)

    def delete_campaign(self, campaign_id: Any) -> dict[str, int]:
        return self.delete(campaign_id)


# Instância padrão opcional para rotas simples. Em aplicações maiores,
# recomenda-se criar a instância no factory e injetá-la nas Blueprints.
campaign_service = CampaignService()

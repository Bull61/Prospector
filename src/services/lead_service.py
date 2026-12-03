"""Serviço de regras de negócio para leads do ProspectorLocal v2.

O serviço coordena validação, persistência, deduplicação e eventos comerciais.
Ele não conhece Flask, HTML, Playwright ou o cliente Gemini.

Uso básico:
    service = LeadService()
    lead = service.create({"campaign_id": 1, "name": "Clínica Exemplo"})
    page = service.list(campaign_id=1, status="novo")

A abertura do WhatsApp é registrada separadamente da confirmação do contato.
Somente ``confirm_contact`` pode registrar que o usuário confirmou o contato.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

try:
    from src.database import (
        VALID_LEAD_STATUSES,
        ConflictError,
        NotFoundError,
        ValidationError,
    )
    from src.repositories.campaign_repository import CampaignRepository
    from src.repositories.interaction_repository import InteractionRepository
    from src.repositories.lead_repository import LeadRepository
    from src.validators.normalization import normalize_phone
except ImportError:  # Compatibilidade quando src/ estiver diretamente no PYTHONPATH.
    from database import (  # type: ignore
        VALID_LEAD_STATUSES,
        ConflictError,
        NotFoundError,
        ValidationError,
    )
    from repositories.campaign_repository import CampaignRepository  # type: ignore
    from repositories.interaction_repository import InteractionRepository  # type: ignore
    from repositories.lead_repository import LeadRepository  # type: ignore
    from validators.normalization import normalize_phone  # type: ignore


_ALLOWED_CREATE_FIELDS = {
    "campaign_id",
    "name",
    "category",
    "address",
    "phone_raw",
    "phone",
    "phone_e164",
    "instagram_url",
    "instagram_handle",
    "website_url",
    "google_place_id",
    "google_maps_url",
    "status",
    "notes",
    "source",
}

_ALLOWED_UPDATE_FIELDS = {
    "name",
    "category",
    "address",
    "phone_raw",
    "phone",
    "phone_e164",
    "instagram_url",
    "instagram_handle",
    "website_url",
    "google_place_id",
    "google_maps_url",
    "status",
    "notes",
    "follow_up_at",
}

_ALLOWED_FILTERS = {
    "campaign_id",
    "status",
    "search",
    "niche",
    "location",
    "has_instagram",
    "has_phone",
    "date_from",
    "date_to",
}

_ALLOWED_SORT_FIELDS = {
    "id",
    "name",
    "category",
    "address",
    "status",
    "created_at",
    "updated_at",
    "phone_e164",
    "campaign_name",
}

_ALLOWED_SOURCES = {"manual", "google_maps", "import", "csv"}
_MAX_PER_PAGE = 200
_MAX_BULK_SIZE = 500
_MAX_SEARCH_LENGTH = 200

# Estados nos quais a confirmação de contato pode avançar o lead para
# "contatado". Estados posteriores não são rebaixados por uma confirmação tardia.
_PRE_CONTACT_STATUSES = {"novo", "qualificado"}


class LeadService:
    """Aplica regras de negócio à entidade Lead.

    Repositórios podem ser injetados para testes ou para utilizar bancos
    SQLite isolados. Quando ``db_path`` é informado, todos os repositórios
    criados pelo serviço apontam para o mesmo arquivo.
    """

    def __init__(
        self,
        repository: Optional[LeadRepository] = None,
        campaign_repository: Optional[CampaignRepository] = None,
        interaction_repository: Optional[InteractionRepository] = None,
        db_path: Optional[str | Path] = None,
    ) -> None:
        if db_path is not None and any(
            item is not None
            for item in (repository, campaign_repository, interaction_repository)
        ):
            raise ValueError(
                "Informe db_path ou injete os repositórios, não ambos."
            )

        self.repository = repository or LeadRepository(db_path=db_path)
        self.campaign_repository = campaign_repository or CampaignRepository(
            db_path=db_path
        )
        self.interaction_repository = interaction_repository or InteractionRepository(
            db_path=db_path
        )

    # ------------------------------------------------------------------
    # Validação comum
    # ------------------------------------------------------------------

    @staticmethod
    def _require_mapping(data: Any, *, label: str) -> Mapping[str, Any]:
        if not isinstance(data, Mapping):
            raise ValidationError(f"{label} devem ser enviados como um objeto.")
        return data

    @staticmethod
    def _validate_id(value: Any, *, field: str = "lead_id") -> int:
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
            raise ValidationError("Parâmetros de paginação inválidos.")
        try:
            parsed_page = int(page)
            parsed_per_page = int(per_page)
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                "page e per_page devem ser números inteiros."
            ) from exc
        if parsed_page < 1:
            raise ValidationError("page deve ser maior ou igual a 1.")
        if not 1 <= parsed_per_page <= _MAX_PER_PAGE:
            raise ValidationError(
                f"per_page deve estar entre 1 e {_MAX_PER_PAGE}."
            )
        return parsed_page, parsed_per_page

    @staticmethod
    def _validate_fields(
        data: Mapping[str, Any], allowed: set[str], *, context: str
    ) -> None:
        unknown = set(data.keys()) - allowed
        if unknown:
            fields = ", ".join(sorted(str(field) for field in unknown))
            raise ValidationError(
                f"Campos não permitidos {context}: {fields}."
            )

    @staticmethod
    def _campaign_id(value: Any) -> int:
        return LeadService._validate_id(value, field="campaign_id")

    def _get_or_raise(self, lead_id: Any) -> dict[str, Any]:
        parsed_id = self._validate_id(lead_id)
        lead = self.repository.get_by_id(parsed_id)
        if lead is None:
            raise NotFoundError(f"Lead {parsed_id} não encontrado.")
        return lead

    def _get_active_campaign_or_raise(self, campaign_id: Any) -> dict[str, Any]:
        parsed_id = self._campaign_id(campaign_id)
        campaign = self.campaign_repository.get_by_id(parsed_id)
        if campaign is None:
            raise NotFoundError(f"Campanha {parsed_id} não encontrada.")
        if campaign.get("status") != "active":
            raise ConflictError(
                "Não é possível adicionar leads a uma campanha arquivada. "
                "Restaure a campanha antes de continuar."
            )
        return campaign

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------

    def create(self, data: Mapping[str, Any]) -> dict[str, Any]:
        """Valida e cria um lead, ou retorna o duplicado identificado.

        A deduplicação e o eventual enriquecimento são realizados pelo
        ``LeadRepository``. O serviço adiciona a regra de que novos cadastros
        devem pertencer a uma campanha ativa.
        """
        payload = self._require_mapping(data, label="Os dados do lead")
        self._validate_fields(
            payload, _ALLOWED_CREATE_FIELDS, context="para criação de lead"
        )

        if "campaign_id" not in payload:
            raise ValidationError("O campo 'campaign_id' é obrigatório.")
        campaign_id = self._campaign_id(payload.get("campaign_id"))
        self._get_active_campaign_or_raise(campaign_id)

        normalized_payload = dict(payload)
        normalized_payload["campaign_id"] = campaign_id
        normalized_payload["name"] = self._required_text(
            payload.get("name"), field="name", max_length=200
        )

        source = payload.get("source", "manual")
        if not isinstance(source, str) or source.strip().lower() not in _ALLOWED_SOURCES:
            raise ValidationError(
                "source deve ser manual, google_maps, import ou csv."
            )
        normalized_payload["source"] = source.strip().lower()

        if payload.get("status") is not None:
            normalized_payload["status"] = self._validate_status(
                payload["status"]
            )

        # O repositório é responsável pela normalização dos campos específicos
        # e pela prevenção de duplicidades na campanha selecionada.
        return self.repository.create(normalized_payload)

    def get(self, lead_id: Any) -> dict[str, Any]:
        """Retorna um lead ou lança NotFoundError."""
        return self._get_or_raise(lead_id)

    def get_by_phone(
        self, phone: Any, *, campaign_id: Optional[Any] = None
    ) -> dict[str, Any]:
        """Localiza um lead pelo telefone normalizado.

        Se campaign_id não for informado, a busca é global e pode retornar o
        primeiro resultado; informe a campanha para uma consulta inequívoca.
        """
        if not isinstance(phone, str) or not phone.strip():
            raise ValidationError("Informe um telefone válido.")
        normalized = normalize_phone(phone)
        if not normalized:
            raise ValidationError("Telefone inválido ou incompleto.")

        parsed_campaign_id = (
            self._campaign_id(campaign_id) if campaign_id is not None else None
        )
        lead = self.repository.get_by_phone(
            normalized, campaign_id=parsed_campaign_id
        )
        if lead is None:
            raise NotFoundError("Nenhum lead encontrado para o telefone informado.")
        return lead

    def list(
        self,
        *,
        filters: Optional[Mapping[str, Any]] = None,
        campaign_id: Optional[Any] = None,
        status: Optional[str] = None,
        search: Optional[str] = None,
        niche: Optional[str] = None,
        location: Optional[str] = None,
        has_instagram: Optional[Any] = None,
        has_phone: Optional[Any] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        page: int = 1,
        per_page: int = 50,
        sort_by: str = "created_at",
        sort_order: str = "desc",
    ) -> dict[str, Any]:
        """Lista leads com filtros combináveis, ordenação e paginação."""
        parsed_page, parsed_per_page = self._validate_page(page, per_page)

        if filters is not None and not isinstance(filters, Mapping):
            raise ValidationError("filters deve ser um objeto.")
        filter_data = dict(filters or {})
        self._validate_fields(
            filter_data, _ALLOWED_FILTERS, context="de pesquisa"
        )

        explicit_filters = {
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
        for key, value in explicit_filters.items():
            if value is not None:
                filter_data[key] = value

        selected_campaign = filter_data.get("campaign_id")
        if selected_campaign not in (None, ""):
            filter_data["campaign_id"] = self._campaign_id(selected_campaign)

        selected_status = filter_data.get("status")
        if selected_status not in (None, ""):
            filter_data["status"] = self._validate_status(selected_status)

        if filter_data.get("search") is not None:
            filter_data["search"] = self._optional_text(
                filter_data["search"], field="search", max_length=_MAX_SEARCH_LENGTH
            )
        for field in ("niche", "location"):
            if filter_data.get(field) is not None:
                filter_data[field] = self._optional_text(
                    filter_data[field], field=field, max_length=200
                )

        if sort_by not in _ALLOWED_SORT_FIELDS:
            raise ValidationError("Campo de ordenação não permitido.")
        if not isinstance(sort_order, str) or sort_order.strip().lower() not in {
            "asc", "desc"
        }:
            raise ValidationError("sort_order deve ser 'asc' ou 'desc'.")

        return self.repository.list(
            filters=filter_data,
            page=parsed_page,
            per_page=parsed_per_page,
            sort_by=sort_by,
            sort_order=sort_order.strip().lower(),
        )

    def update(
        self, lead_id: Any, fields: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Atualiza os campos permitidos de um lead existente.

        campaign_id não é editável por esta operação. A movimentação entre
        campanhas exige um fluxo próprio de validação de duplicidade e será
        implementada separadamente, evitando uma transferência parcial.
        """
        parsed_id = self._validate_id(lead_id)
        payload = self._require_mapping(fields, label="Os campos de atualização")
        self._validate_fields(
            payload, _ALLOWED_UPDATE_FIELDS, context="para atualização de lead"
        )
        if not payload:
            raise ValidationError("Informe ao menos um campo para atualização.")

        self._get_or_raise(parsed_id)

        normalized = dict(payload)
        if "name" in normalized:
            normalized["name"] = self._required_text(
                normalized["name"], field="name", max_length=200
            )
        if "status" in normalized:
            normalized["status"] = self._validate_status(normalized["status"])
        if "category" in normalized:
            normalized["category"] = self._optional_text(
                normalized["category"], field="category", max_length=200
            )
        if "notes" in normalized:
            normalized["notes"] = self._optional_text(
                normalized["notes"], field="notes", max_length=10000
            )
        phone_inputs = [
            key for key in ("phone", "phone_e164", "phone_raw")
            if key in normalized
        ]
        if len(phone_inputs) > 1:
            raise ValidationError(
                "Informe apenas um dos campos phone, phone_raw ou phone_e164."
            )
        if "phone" in normalized:
            normalized["phone_raw"] = normalized.pop("phone")
        if "phone_e164" in normalized:
            # Aceita E.164 como entrada, mas delega a validação ao repositório.
            normalized["phone_raw"] = normalized.pop("phone_e164")

        updated = self.repository.update(parsed_id, normalized)
        if updated is None:
            raise NotFoundError(f"Lead {parsed_id} não encontrado.")
        return updated

    def delete(self, lead_id: Any) -> bool:
        """Exclui um lead e seus registros dependentes."""
        parsed_id = self._validate_id(lead_id)
        self._get_or_raise(parsed_id)
        deleted = self.repository.delete(parsed_id)
        if not deleted:
            raise NotFoundError(f"Lead {parsed_id} não encontrado.")
        return True

    # ------------------------------------------------------------------
    # Ações em lote
    # ------------------------------------------------------------------

    def bulk_update(
        self, lead_ids: Sequence[Any], fields: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Atualiza status e/ou observações de até 500 leads."""
        ids = self._validate_lead_ids(lead_ids)
        payload = self._require_mapping(fields, label="Os campos em lote")
        if not payload:
            raise ValidationError("Informe os campos da atualização em lote.")
        self._validate_fields(
            payload, {"status", "notes"}, context="para atualização em lote"
        )

        normalized = dict(payload)
        if "status" in normalized:
            normalized["status"] = self._validate_status(normalized["status"])
        if "notes" in normalized:
            normalized["notes"] = self._optional_text(
                normalized["notes"], field="notes", max_length=10000
            )
        return self.repository.bulk_update(ids, normalized)

    def bulk_delete(self, lead_ids: Sequence[Any]) -> dict[str, int]:
        """Exclui os leads selecionados em uma operação de repositório."""
        ids = self._validate_lead_ids(lead_ids)
        return self.repository.bulk_delete(ids)

    # ------------------------------------------------------------------
    # Funil e eventos comerciais
    # ------------------------------------------------------------------

    def change_status(self, lead_id: Any, status: str) -> dict[str, Any]:
        """Altera explicitamente o status do lead."""
        self._validate_status(status)
        return self.update(lead_id, {"status": status})

    def record_whatsapp_opened(
        self,
        lead_id: Any,
        *,
        draft_id: Optional[Any] = None,
        content: Optional[str] = None,
    ) -> dict[str, Any]:
        """Registra a abertura do WhatsApp sem alterar o funil.

        Este evento não representa confirmação de envio da mensagem.
        """
        parsed_id = self._validate_id(lead_id)
        self._get_or_raise(parsed_id)
        metadata: dict[str, Any] = {}
        if draft_id is not None:
            metadata["draft_id"] = self._validate_id(
                draft_id, field="draft_id"
            )
        return self.interaction_repository.create(
            parsed_id,
            "whatsapp_opened",
            content or "WhatsApp aberto a partir do ProspectorLocal.",
            metadata,
        )

    def confirm_contact(
        self,
        lead_id: Any,
        *,
        content: Optional[str] = None,
        metadata: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        """Registra confirmação humana de que o contato foi realizado.

        Leads em ``novo`` ou ``qualificado`` avançam para ``contatado``.
        Leads em etapas posteriores não são rebaixados. A confirmação é
        registrada no histórico independentemente do estado atual.
        """
        parsed_id = self._validate_id(lead_id)
        current = self._get_or_raise(parsed_id)
        if metadata is not None and not isinstance(metadata, Mapping):
            raise ValidationError("metadata deve ser um objeto.")

        updated = current
        if current.get("status") in _PRE_CONTACT_STATUSES:
            updated = self.update(parsed_id, {"status": "contatado"})

        event_metadata = dict(metadata or {})
        event_metadata["status_after_confirmation"] = updated.get("status")
        event = self.interaction_repository.create(
            parsed_id,
            "contact_confirmed",
            content or "O usuário confirmou que realizou o contato.",
            event_metadata,
        )

        updated["last_interaction"] = event
        return updated

    def add_interaction(
        self,
        lead_id: Any,
        interaction_type: str,
        content: Optional[str] = None,
        metadata: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        """Registra uma interação sem alterar o status do lead."""
        parsed_id = self._validate_id(lead_id)
        self._get_or_raise(parsed_id)
        return self.interaction_repository.create(
            parsed_id,
            interaction_type,
            content,
            metadata,
        )

    def list_interactions(
        self,
        lead_id: Any,
        *,
        page: int = 1,
        per_page: int = 50,
    ) -> dict[str, Any]:
        """Retorna o histórico paginado de um lead."""
        parsed_id = self._validate_id(lead_id)
        self._get_or_raise(parsed_id)
        parsed_page, parsed_per_page = self._validate_page(page, per_page)
        return self.interaction_repository.list_for_lead(
            parsed_id,
            page=parsed_page,
            per_page=parsed_per_page,
        )

    def count_by_status(
        self, *, campaign_id: Optional[Any] = None
    ) -> dict[str, int]:
        """Retorna a distribuição do funil geral ou de uma campanha."""
        parsed_campaign_id = (
            self._campaign_id(campaign_id) if campaign_id is not None else None
        )
        return self.repository.count_by_status(campaign_id=parsed_campaign_id)

    # ------------------------------------------------------------------
    # Helpers de validação
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_status(status: Any) -> str:
        if not isinstance(status, str):
            raise ValidationError("O status do lead deve ser textual.")
        normalized = status.strip().lower()
        if normalized not in VALID_LEAD_STATUSES:
            raise ValidationError(
                "Status inválido. Valores permitidos: "
                + ", ".join(sorted(VALID_LEAD_STATUSES))
                + "."
            )
        return normalized

    @staticmethod
    def _required_text(value: Any, *, field: str, max_length: int) -> str:
        if not isinstance(value, str):
            raise ValidationError(f"O campo '{field}' deve ser textual.")
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValidationError(f"O campo '{field}' é obrigatório.")
        if len(cleaned) > max_length:
            raise ValidationError(
                f"O campo '{field}' deve ter no máximo {max_length} caracteres."
            )
        return cleaned

    @staticmethod
    def _optional_text(
        value: Any, *, field: str, max_length: int
    ) -> Optional[str]:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValidationError(f"O campo '{field}' deve ser textual.")
        cleaned = value.strip()
        if len(cleaned) > max_length:
            raise ValidationError(
                f"O campo '{field}' deve ter no máximo {max_length} caracteres."
            )
        return cleaned or None

    @staticmethod
    def _validate_lead_ids(lead_ids: Sequence[Any]) -> list[int]:
        if isinstance(lead_ids, (str, bytes)) or not isinstance(
            lead_ids, (list, tuple, set)
        ):
            raise ValidationError("lead_ids deve ser uma lista de identificadores.")
        if not lead_ids:
            raise ValidationError("Selecione ao menos um lead.")
        if len(lead_ids) > _MAX_BULK_SIZE:
            raise ValidationError(
                f"A operação em lote aceita no máximo {_MAX_BULK_SIZE} leads."
            )

        parsed: list[int] = []
        seen: set[int] = set()
        for value in lead_ids:
            lead_id = LeadService._validate_id(value)
            if lead_id not in seen:
                parsed.append(lead_id)
                seen.add(lead_id)
        return parsed

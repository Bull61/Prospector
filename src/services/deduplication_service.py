"""Serviço de deduplicação e enriquecimento de leads do ProspectorLocal v2.

A regra transacional de identidade permanece no LeadRepository, que consulta os
identificadores já persistidos e aplica as restrições únicas do SQLite. Este
serviço fornece uma entrada única para scraper, importação CSV e cadastro
programático: normaliza candidatos, classifica a evidência disponível, chama
as regras de negócio de LeadService e consolida os resultados de lotes.

Política de segurança:
- Google Place ID, telefone E.164 e handle do Instagram são evidências fortes.
- Nome + endereço normalizados são uma evidência de fallback.
- Somente o nome não é suficiente para mesclar registros automaticamente.
  Nesse caso o candidato é devolvido como ``review_required`` para evitar que
  duas empresas homônimas sejam confundidas.
- A mesma empresa pode existir em campanhas diferentes, pois a unicidade é
  aplicada dentro da campanha pelo banco/repositório.

Uso básico:
    service = DeduplicationService(db_path="instance/prospector.db")
    outcome = service.process_candidate({
        "campaign_id": 1,
        "name": "Clínica Exemplo",
        "address": "Brasília - DF",
        "phone": "(61) 99999-9999",
        "source": "google_maps",
    })

O serviço não executa SQL diretamente e não depende de Flask ou Playwright.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional

try:
    from src.database import ConflictError, NotFoundError, ValidationError
    from src.services.lead_service import LeadService
    from src.validators.normalization import (
        clean_text,
        comparison_key,
        normalize_address,
        normalize_google_maps_url,
        normalize_instagram,
        normalize_name,
        normalize_phone,
        normalize_website,
    )
except ImportError:  # Compatibilidade quando src/ estiver diretamente no PYTHONPATH.
    from database import ConflictError, NotFoundError, ValidationError  # type: ignore
    from services.lead_service import LeadService  # type: ignore
    from validators.normalization import (  # type: ignore
        clean_text,
        comparison_key,
        normalize_address,
        normalize_google_maps_url,
        normalize_instagram,
        normalize_name,
        normalize_phone,
        normalize_website,
    )


_ALLOWED_SOURCES = {"manual", "google_maps", "import", "csv"}
_MAX_BATCH_SIZE = 5_000


class DeduplicationService:
    """Orquestra a deduplicação sem duplicar regras de persistência.

    Args:
        lead_service: serviço de leads opcional, útil para injeção em testes.
        db_path: caminho SQLite encaminhado ao LeadService padrão.

    Informe ``lead_service`` ou ``db_path``; não informe ambos.
    """

    def __init__(
        self,
        lead_service: Optional[LeadService] = None,
        db_path: Optional[str | Path] = None,
    ) -> None:
        if lead_service is not None and db_path is not None:
            raise ValueError("Informe lead_service ou db_path, não ambos.")

        self.lead_service = lead_service or LeadService(db_path=db_path)

    # ------------------------------------------------------------------
    # Normalização e classificação de evidência
    # ------------------------------------------------------------------

    @staticmethod
    def _first(data: Mapping[str, Any], *names: str) -> Any:
        for name in names:
            value = data.get(name)
            if value is not None and value != "":
                return value
        return None

    @staticmethod
    def _validate_campaign_id(value: Any) -> int:
        if isinstance(value, bool):
            raise ValidationError("campaign_id deve ser um inteiro positivo.")
        try:
            campaign_id = int(value)
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                "campaign_id deve ser um inteiro positivo."
            ) from exc
        if campaign_id <= 0:
            raise ValidationError("campaign_id deve ser um inteiro positivo.")
        return campaign_id

    @classmethod
    def normalize_candidate(
        cls,
        candidate: Mapping[str, Any],
        *,
        campaign_id: Optional[Any] = None,
        default_source: str = "manual",
    ) -> dict[str, Any]:
        """Converte um candidato bruto em payload canônico aceito por LeadService.

        Aceita aliases comuns do scraper legado (por exemplo ``nome_negocio``,
        ``telefone`` e ``instagram``), mas retorna somente os campos suportados
        pela operação de criação do LeadService.
        """
        if not isinstance(candidate, Mapping):
            raise ValidationError("Cada candidato deve ser um objeto.")

        resolved_campaign_id = (
            campaign_id
            if campaign_id is not None
            else candidate.get("campaign_id")
        )
        normalized_campaign_id = cls._validate_campaign_id(
            resolved_campaign_id
        )

        raw_name = cls._first(candidate, "name", "nome_negocio", "business_name", "nome")
        name = normalize_name(raw_name)
        if not name:
            raise ValidationError("O nome do estabelecimento é obrigatório.")

        raw_phone = cls._first(
            candidate, "phone_raw", "phone", "telefone", "phone_e164"
        )
        phone_raw = clean_text(raw_phone, max_length=80) if raw_phone is not None else None
        phone_e164 = normalize_phone(phone_raw) if phone_raw else None

        raw_instagram = cls._first(
            candidate,
            "instagram_url",
            "instagram_handle",
            "instagram",
            "instagram_link",
        )
        instagram_url, instagram_handle = normalize_instagram(raw_instagram)

        raw_category = cls._first(
            candidate, "category", "niche", "nicho_busca", "categoria"
        )
        category = clean_text(raw_category, max_length=200) if raw_category else None

        raw_address = cls._first(
            candidate, "address", "endereco_busca", "endereco", "location"
        )
        address = normalize_address(raw_address)

        raw_website = cls._first(candidate, "website_url", "website", "site")
        website_url = normalize_website(raw_website)

        raw_maps_url = cls._first(
            candidate, "google_maps_url", "maps_url", "url_google_maps"
        )
        google_maps_url = normalize_google_maps_url(raw_maps_url)

        raw_place_id = cls._first(candidate, "google_place_id", "place_id")
        google_place_id = clean_text(raw_place_id, max_length=300)

        raw_notes = cls._first(candidate, "notes", "observations", "observacoes")
        notes = clean_text(raw_notes, max_length=10_000) if raw_notes else None

        source = candidate.get("source", default_source)
        if not isinstance(source, str) or source.strip().lower() not in _ALLOWED_SOURCES:
            raise ValidationError(
                "source deve ser manual, google_maps, import ou csv."
            )

        status = candidate.get("status", candidate.get("status_funil", "novo"))
        if not isinstance(status, str):
            raise ValidationError("status deve ser textual.")

        return {
            "campaign_id": normalized_campaign_id,
            "name": name,
            "category": category,
            "address": address,
            "phone_raw": phone_raw,
            "phone_e164": phone_e164,
            "instagram_url": instagram_url,
            "instagram_handle": instagram_handle,
            "website_url": website_url,
            "google_place_id": google_place_id,
            "google_maps_url": google_maps_url,
            "status": status.strip().lower(),
            "notes": notes,
            "source": source.strip().lower(),
        }

    @staticmethod
    def identity_evidence(candidate: Mapping[str, Any]) -> dict[str, str]:
        """Classifica a evidência mais forte disponível no candidato.

        ``basis`` descreve os dados que o candidato apresenta; não afirma qual
        identificador foi efetivamente responsável por encontrar um duplicado.
        A decisão efetiva é feita transacionalmente por LeadRepository.
        """
        if candidate.get("google_place_id"):
            return {"basis": "google_place_id", "confidence": "high"}
        if candidate.get("phone_e164"):
            return {"basis": "phone_e164", "confidence": "high"}
        if candidate.get("instagram_handle"):
            return {"basis": "instagram_handle", "confidence": "high"}

        name_key = comparison_key(candidate.get("name"))
        address_key = comparison_key(candidate.get("address"))
        if name_key and address_key:
            return {"basis": "name_and_address", "confidence": "medium"}

        return {"basis": "name_only", "confidence": "low"}

    # ------------------------------------------------------------------
    # Candidato individual
    # ------------------------------------------------------------------

    def process_candidate(
        self,
        candidate: Mapping[str, Any],
        *,
        campaign_id: Optional[Any] = None,
        default_source: str = "manual",
    ) -> dict[str, Any]:
        """Normaliza e persiste um candidato, retornando a classificação.

        Candidatos que possuem somente o nome não são mesclados nem inseridos
        automaticamente. Eles retornam ``review_required`` porque a chave
        fallback do banco depende também do endereço e o nome isolado pode
        representar estabelecimentos distintos.
        """
        payload = self.normalize_candidate(
            candidate,
            campaign_id=campaign_id,
            default_source=default_source,
        )
        evidence = self.identity_evidence(payload)

        if evidence["basis"] == "name_only":
            return {
                "action": "review_required",
                "persisted": False,
                "duplicate": False,
                "enriched": False,
                "lead_id": None,
                "name": payload["name"],
                "identity": evidence,
                "reason": (
                    "O candidato não possui Google Place ID, telefone, Instagram "
                    "ou endereço. O nome isolado não é suficiente para uma "
                    "deduplicação segura."
                ),
                "candidate": payload,
            }

        result = self.lead_service.create(payload)
        created = bool(result.get("created"))
        duplicate = bool(result.get("duplicate"))
        enriched = bool(result.get("enriched"))

        if created:
            action = "inserted"
        elif duplicate and enriched:
            action = "enriched_duplicate"
        elif duplicate:
            action = "duplicate"
        else:
            # Proteção para implementações customizadas de LeadService.
            action = "processed"

        return {
            "action": action,
            "persisted": True,
            "created": created,
            "duplicate": duplicate,
            "enriched": enriched,
            "lead_id": result.get("id"),
            "name": result.get("name", payload["name"]),
            "identity": evidence,
            "lead": result,
        }

    # ------------------------------------------------------------------
    # Processamento de lote
    # ------------------------------------------------------------------

    def process_batch(
        self,
        candidates: Iterable[Mapping[str, Any]],
        *,
        campaign_id: Optional[Any] = None,
        default_source: str = "manual",
        on_result: Optional[Callable[[dict[str, Any]], None]] = None,
        max_items: int = _MAX_BATCH_SIZE,
    ) -> dict[str, Any]:
        """Processa candidatos individualmente e retorna um resumo.

        Erros de validação, ausência de campanha e conflitos são registrados
        por item, sem interromper o restante do lote. Erros inesperados não
        são absorvidos: devem chegar ao worker para que o job seja marcado
        corretamente como parcial ou falho.

        ``on_result`` é chamado após cada item, inclusive itens que exigem
        revisão ou falharam por erro de domínio. Pode ser usado pelo worker
        para atualizar progresso e contadores do scraping job.
        """
        if isinstance(max_items, bool) or not isinstance(max_items, int) or max_items < 1:
            raise ValidationError("max_items deve ser um inteiro positivo.")
        if max_items > _MAX_BATCH_SIZE:
            raise ValidationError(
                f"O lote não pode exceder {_MAX_BATCH_SIZE} candidatos."
            )

        summary: dict[str, Any] = {
            "total": 0,
            "inserted": 0,
            "duplicates": 0,
            "enriched": 0,
            "review_required": 0,
            "errors": 0,
            "items": [],
        }

        for index, candidate in enumerate(candidates, start=1):
            if index > max_items:
                raise ValidationError(
                    f"O lote excedeu o limite de {max_items} candidatos."
                )

            summary["total"] += 1
            candidate_name = None
            if isinstance(candidate, Mapping):
                candidate_name = self._first(
                    candidate, "name", "nome_negocio", "business_name", "nome"
                )

            try:
                outcome = self.process_candidate(
                    candidate,
                    campaign_id=campaign_id,
                    default_source=default_source,
                )
            except (ValidationError, NotFoundError, ConflictError) as exc:
                summary["errors"] += 1
                outcome = {
                    "action": "error",
                    "persisted": False,
                    "duplicate": False,
                    "enriched": False,
                    "lead_id": None,
                    "name": clean_text(candidate_name, max_length=200),
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                    "index": index,
                }
            else:
                outcome["index"] = index
                if outcome["action"] == "inserted":
                    summary["inserted"] += 1
                elif outcome["action"] == "duplicate":
                    summary["duplicates"] += 1
                elif outcome["action"] == "enriched_duplicate":
                    summary["duplicates"] += 1
                    summary["enriched"] += 1
                elif outcome["action"] == "review_required":
                    summary["review_required"] += 1

            summary["items"].append(outcome)
            if on_result is not None:
                on_result(outcome)

        return summary


__all__ = ["DeduplicationService"]

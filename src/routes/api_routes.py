"""Rotas REST da API do ProspectorLocal v2.

A Blueprint conecta a camada HTTP aos serviços da aplicação. Este módulo não
executa SQL diretamente, não inicializa o banco e não inicia o worker de
scraping. A inicialização do banco e do worker deve ser feita pelo app factory.

Uso:
    from flask import Flask
    from src.routes.api_routes import create_api_blueprint

    app = Flask(__name__)
    app.register_blueprint(create_api_blueprint(), url_prefix="/api")

Para testes, os serviços podem ser injetados em ``create_api_blueprint``:
    create_api_blueprint(services={"leads": lead_service})

Resposta padrão:
    {"success": true, "data": ...}

Erros:
    {"success": false, "error": {"code": ..., "message": ...}}
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Optional

from flask import Blueprint, jsonify, request, send_file
from werkzeug.exceptions import HTTPException

try:
    from src.database import (
        ConflictError,
        NotFoundError,
        ValidationError,
    )
    from src.repositories.template_repository import TemplateRepository
    from src.services.ai_service import (
        AIConfigurationError,
        AIService,
        AIServiceError,
    )
    from src.services.campaign_service import CampaignService
    from src.services.dashboard_service import DashboardService
    from src.services.lead_service import LeadService
    from src.services.report_service import ReportService
    from src.services.scraping_service import ScrapingService
    from src.services.whatsapp_service import (
        WhatsAppQRCodeUnavailable,
        WhatsAppService,
        WhatsAppServiceError,
    )
except ImportError:  # Compatibilidade com src/ diretamente no PYTHONPATH.
    from database import ConflictError, NotFoundError, ValidationError  # type: ignore
    from repositories.template_repository import TemplateRepository  # type: ignore
    from services.ai_service import (  # type: ignore
        AIConfigurationError,
        AIService,
        AIServiceError,
    )
    from services.campaign_service import CampaignService  # type: ignore
    from services.dashboard_service import DashboardService  # type: ignore
    from services.lead_service import LeadService  # type: ignore
    from services.report_service import ReportService  # type: ignore
    from services.scraping_service import ScrapingService  # type: ignore
    from services.whatsapp_service import (  # type: ignore
        WhatsAppQRCodeUnavailable,
        WhatsAppService,
        WhatsAppServiceError,
    )


logger = logging.getLogger("ProspectorLocal.api")
DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200
MAX_REPORT_LIMIT = 50_000


def _success(data: Any, status: int = 200, **extra: Any):
    """Padroniza respostas bem-sucedidas da API."""
    payload: dict[str, Any] = {"success": True, "data": data}
    if extra:
        payload.update(extra)
    return jsonify(payload), status


def _failure(message: str, status: int, code: str):
    """Padroniza respostas de erro sem expor detalhes internos."""
    return jsonify(
        {
            "success": False,
            "error": {"code": code, "message": message},
        }
    ), status


def _json_object(*, required: bool = True) -> dict[str, Any]:
    """Lê um objeto JSON; rejeita arrays, escalares e corpos ausentes."""
    payload = request.get_json(silent=True)
    if payload is None and not required:
        return {}
    if not isinstance(payload, dict):
        raise ValidationError("O corpo da requisição deve ser um objeto JSON.")
    return payload


def _parse_int(
    value: Any,
    *,
    field: str,
    default: Optional[int] = None,
    minimum: int = 1,
    maximum: Optional[int] = None,
) -> Optional[int]:
    """Converte um parâmetro inteiro e produz erro de validação previsível."""
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise ValidationError(f"O parâmetro '{field}' deve ser um número inteiro.")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError(
            f"O parâmetro '{field}' deve ser um número inteiro."
        ) from exc
    if isinstance(value, float) and not value.is_integer():
        raise ValidationError(f"O parâmetro '{field}' deve ser um número inteiro.")
    if parsed < minimum:
        raise ValidationError(
            f"O parâmetro '{field}' deve ser maior ou igual a {minimum}."
        )
    if maximum is not None and parsed > maximum:
        raise ValidationError(
            f"O parâmetro '{field}' deve ser menor ou igual a {maximum}."
        )
    return parsed


def _parse_bool(
    value: Any,
    *,
    field: str,
    default: Optional[bool] = None,
) -> Optional[bool]:
    """Interpreta booleanos de query string ou JSON sem coerção ambígua."""
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().casefold()
        if normalized in {"1", "true", "yes", "on", "sim"}:
            return True
        if normalized in {"0", "false", "no", "off", "nao", "não"}:
            return False
    raise ValidationError(
        f"O parâmetro '{field}' deve ser verdadeiro ou falso."
    )


def _optional_text(value: Any, *, field: str) -> Optional[str]:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValidationError(f"O parâmetro '{field}' deve ser textual.")
    cleaned = value.strip()
    return cleaned or None


def _report_filters(report_type: str, source: Mapping[str, Any]) -> dict[str, Any]:
    """Monta somente os filtros reconhecidos pelo relatório solicitado."""
    campaign_value = source.get("campaign_id")
    campaign_id = None if campaign_value in (None, "") else campaign_value
    limit = _parse_int(
        source.get("limit"),
        field="limit",
        default=10_000,
        minimum=1,
        maximum=MAX_REPORT_LIMIT,
    )

    if report_type == "leads":
        return {
            "campaign_id": campaign_id,
            "status": source.get("status") or None,
            "date_from": source.get("date_from") or None,
            "date_to": source.get("date_to") or None,
            "search": source.get("search") or None,
            "limit": limit,
        }

    if report_type == "campaigns":
        return {
            "campaign_id": campaign_id,
            "include_archived": _parse_bool(
                source.get("include_archived"),
                field="include_archived",
                default=True,
            ),
            "lead_date_from": source.get("date_from") or None,
            "lead_date_to": source.get("date_to") or None,
        }

    if report_type in {"scraping_jobs", "scraping", "jobs"}:
        return {
            "campaign_id": campaign_id,
            "status": source.get("status") or None,
            "date_from": source.get("date_from") or None,
            "date_to": source.get("date_to") or None,
            "limit": limit,
        }

    if report_type in {"activities", "activity", "activities_history"}:
        return {
            "campaign_id": campaign_id,
            "lead_id": (None if source.get("lead_id") in (None, "") else source.get("lead_id")),
            "interaction_type": source.get("interaction_type") or None,
            "date_from": source.get("date_from") or None,
            "date_to": source.get("date_to") or None,
            "limit": limit,
        }

    # Deixa a validação do nome/categoria a cargo do ReportService.
    return {"limit": limit}


def create_api_blueprint(
    services: Optional[Mapping[str, Any]] = None,
    *,
    db_path: Optional[str | Path] = None,
    name: str = "prospector_api",
) -> Blueprint:
    """Cria a Blueprint REST e conecta as instâncias dos serviços.

    ``services`` aceita as chaves ``campaigns``, ``leads``, ``scraping``,
    ``ai``, ``whatsapp``, ``dashboard`` e ``reports``. Serviços não fornecidos
    são instanciados automaticamente. Quando ``db_path`` é informado, todas
    as instâncias padrão usam o mesmo banco SQLite.
    """
    if services is not None and not isinstance(services, Mapping):
        raise TypeError("services deve ser um mapeamento de serviços.")
    if db_path is not None and not isinstance(db_path, (str, Path)):
        raise TypeError("db_path deve ser um caminho textual ou Path.")

    injected = dict(services or {})
    campaigns = injected.get("campaigns") or CampaignService(db_path=db_path)
    leads = injected.get("leads") or LeadService(db_path=db_path)
    scraping = injected.get("scraping") or ScrapingService(db_path=db_path)
    templates = injected.get("templates") or TemplateRepository(db_path=db_path)
    ai = injected.get("ai") or AIService(
        lead_service=leads,
        template_repository=templates,
        interaction_repository=leads.interaction_repository,
    )
    whatsapp = injected.get("whatsapp") or WhatsAppService(lead_service=leads)
    dashboard = injected.get("dashboard") or DashboardService(db_path=db_path)
    reports = injected.get("reports") or ReportService(db_path=db_path)

    blueprint = Blueprint(name, __name__)

    # ------------------------------------------------------------------
    # Tratamento centralizado de erros
    # ------------------------------------------------------------------

    @blueprint.errorhandler(ValidationError)
    def handle_validation_error(error: ValidationError):
        return _failure(str(error), 400, "validation_error")

    @blueprint.errorhandler(NotFoundError)
    def handle_not_found_error(error: NotFoundError):
        return _failure(str(error), 404, "not_found")

    @blueprint.errorhandler(ConflictError)
    def handle_conflict_error(error: ConflictError):
        return _failure(str(error), 409, "conflict")

    @blueprint.errorhandler(AIConfigurationError)
    def handle_ai_configuration_error(error: AIConfigurationError):
        return _failure(
            "A geração por IA não está configurada. Verifique a chave da API Gemini.",
            503,
            "ai_not_configured",
        )

    @blueprint.errorhandler(AIServiceError)
    def handle_ai_error(error: AIServiceError):
        logger.warning("Falha no serviço de IA: %s", error)
        return _failure("Não foi possível gerar a mensagem neste momento.", 502, "ai_error")

    @blueprint.errorhandler(WhatsAppQRCodeUnavailable)
    def handle_qr_unavailable(error: WhatsAppQRCodeUnavailable):
        return _failure(str(error), 503, "qr_code_unavailable")

    @blueprint.errorhandler(WhatsAppServiceError)
    def handle_whatsapp_error(error: WhatsAppServiceError):
        return _failure(str(error), 400, "whatsapp_error")

    @blueprint.errorhandler(Exception)
    def handle_unexpected_error(error: Exception):
        if isinstance(error, HTTPException):
            return _failure(error.description, error.code or 500, "http_error")
        logger.exception("Erro não tratado em uma rota da API.")
        return _failure(
            "Ocorreu um erro interno ao processar a solicitação.",
            500,
            "internal_error",
        )

    # ------------------------------------------------------------------
    # Saúde da API
    # ------------------------------------------------------------------

    @blueprint.get("/health")
    def health():
        return _success({"service": "ProspectorLocal API", "status": "ok"})

    # ------------------------------------------------------------------
    # Campanhas
    # ------------------------------------------------------------------

    @blueprint.get("/campaigns")
    def list_campaigns():
        status = request.args.get("status", "active").strip().casefold()
        if status in {"all", "any", "todos", "todas", ""}:
            status = None
        result = campaigns.list(
            status=status,
            search=_optional_text(request.args.get("search"), field="search"),
            page=_parse_int(request.args.get("page"), field="page", default=1),
            per_page=_parse_int(
                request.args.get("per_page"),
                field="per_page",
                default=20,
                maximum=MAX_PAGE_SIZE,
            ),
            sort_by=request.args.get("sort_by", "created_at"),
            sort_order=request.args.get("sort_order", "desc"),
        )
        return _success(result)

    @blueprint.post("/campaigns")
    def create_campaign():
        campaign = campaigns.create(_json_object())
        return _success(campaign, 201)

    @blueprint.get("/campaigns/<int:campaign_id>")
    def get_campaign(campaign_id: int):
        return _success(campaigns.get(campaign_id))

    @blueprint.route("/campaigns/<int:campaign_id>", methods=["PUT", "PATCH"])
    def update_campaign(campaign_id: int):
        return _success(campaigns.update(campaign_id, _json_object()))

    @blueprint.delete("/campaigns/<int:campaign_id>")
    def delete_campaign(campaign_id: int):
        return _success(campaigns.delete(campaign_id))

    @blueprint.post("/campaigns/<int:campaign_id>/archive")
    def archive_campaign(campaign_id: int):
        return _success(campaigns.archive(campaign_id))

    @blueprint.post("/campaigns/<int:campaign_id>/restore")
    def restore_campaign(campaign_id: int):
        return _success(campaigns.restore(campaign_id))

    # ------------------------------------------------------------------
    # Leads
    # ------------------------------------------------------------------

    @blueprint.get("/leads")
    def list_leads():
        result = leads.list(
            campaign_id=_parse_int(
                request.args.get("campaign_id"), field="campaign_id", default=None
            ),
            status=(
                None
                if (request.args.get("status") or "").strip().casefold()
                in {"all", "any", "todos", "todas"}
                else _optional_text(request.args.get("status"), field="status")
            ),
            search=_optional_text(request.args.get("search"), field="search"),
            niche=_optional_text(request.args.get("niche"), field="niche"),
            location=_optional_text(request.args.get("location"), field="location"),
            has_instagram=_parse_bool(
                request.args.get("has_instagram"), field="has_instagram", default=None
            ),
            has_phone=_parse_bool(
                request.args.get("has_phone"), field="has_phone", default=None
            ),
            date_from=request.args.get("date_from") or None,
            date_to=request.args.get("date_to") or None,
            page=_parse_int(request.args.get("page"), field="page", default=1),
            per_page=_parse_int(
                request.args.get("per_page"),
                field="per_page",
                default=DEFAULT_PAGE_SIZE,
                maximum=MAX_PAGE_SIZE,
            ),
            sort_by=request.args.get("sort_by", "created_at"),
            sort_order=request.args.get("sort_order", "desc"),
        )
        return _success(result)

    @blueprint.post("/leads")
    def create_lead():
        lead = leads.create(_json_object())
        return _success(lead, 201)

    @blueprint.get("/leads/<int:lead_id>")
    def get_lead(lead_id: int):
        return _success(leads.get(lead_id))

    @blueprint.route("/leads/<int:lead_id>", methods=["PUT", "PATCH"])
    def update_lead(lead_id: int):
        return _success(leads.update(lead_id, _json_object()))

    @blueprint.delete("/leads/<int:lead_id>")
    def delete_lead(lead_id: int):
        return _success(leads.delete(lead_id))

    @blueprint.post("/leads/bulk-update")
    def bulk_update_leads():
        payload = _json_object()
        lead_ids = payload.get("lead_ids")
        fields = payload.get("fields")
        if not isinstance(lead_ids, list) or not lead_ids:
            raise ValidationError("lead_ids deve ser uma lista não vazia.")
        if not isinstance(fields, dict) or not fields:
            raise ValidationError("fields deve ser um objeto não vazio.")
        return _success(leads.bulk_update(lead_ids, fields))

    @blueprint.post("/leads/bulk-delete")
    def bulk_delete_leads():
        payload = _json_object()
        lead_ids = payload.get("lead_ids")
        if not isinstance(lead_ids, list) or not lead_ids:
            raise ValidationError("lead_ids deve ser uma lista não vazia.")
        return _success(leads.bulk_delete(lead_ids))

    @blueprint.post("/leads/<int:lead_id>/status")
    def change_lead_status(lead_id: int):
        payload = _json_object()
        status = payload.get("status")
        if not isinstance(status, str) or not status.strip():
            raise ValidationError("O campo 'status' é obrigatório.")
        return _success(leads.change_status(lead_id, status.strip()))

    @blueprint.get("/leads/<int:lead_id>/interactions")
    def list_lead_interactions(lead_id: int):
        return _success(
            leads.list_interactions(
                lead_id,
                page=_parse_int(request.args.get("page"), field="page", default=1),
                per_page=_parse_int(
                    request.args.get("per_page"),
                    field="per_page",
                    default=50,
                    maximum=MAX_PAGE_SIZE,
                ),
            )
        )

    @blueprint.post("/leads/<int:lead_id>/interactions")
    def create_lead_interaction(lead_id: int):
        payload = _json_object()
        interaction_type = payload.get("interaction_type", payload.get("type"))
        if not isinstance(interaction_type, str) or not interaction_type.strip():
            raise ValidationError("O campo 'interaction_type' é obrigatório.")
        metadata = payload.get("metadata") or {}
        if not isinstance(metadata, dict):
            raise ValidationError("metadata deve ser um objeto JSON.")
        return _success(
            leads.add_interaction(
                lead_id,
                interaction_type.strip(),
                content=payload.get("content"),
                metadata=metadata,
            ),
            201,
        )

    # ------------------------------------------------------------------
    # Templates de mensagens
    # ------------------------------------------------------------------

    @blueprint.get("/templates")
    def list_templates():
        return _success(
            templates.list(
                campaign_id=_parse_int(
                    request.args.get("campaign_id"),
                    field="campaign_id",
                    default=None,
                ),
                include_global=_parse_bool(
                    request.args.get("include_global"),
                    field="include_global",
                    default=True,
                ),
                all_scopes=_parse_bool(
                    request.args.get("all_scopes"),
                    field="all_scopes",
                    default=False,
                ),
                is_active=_parse_bool(
                    request.args.get("is_active"),
                    field="is_active",
                    default=None,
                ),
                search=_optional_text(request.args.get("search"), field="search"),
                page=_parse_int(request.args.get("page"), field="page", default=1),
                per_page=_parse_int(
                    request.args.get("per_page"),
                    field="per_page",
                    default=20,
                    maximum=MAX_PAGE_SIZE,
                ),
                sort_by=request.args.get("sort_by", "updated_at"),
                sort_order=request.args.get("sort_order", "desc"),
            )
        )

    @blueprint.post("/templates")
    def create_template():
        return _success(templates.create(_json_object()), 201)

    @blueprint.get("/templates/<int:template_id>")
    def get_template(template_id: int):
        template = templates.get_by_id(template_id)
        if template is None:
            raise NotFoundError(f"Template {template_id} não encontrado.")
        return _success(template)

    @blueprint.route("/templates/<int:template_id>", methods=["PUT", "PATCH"])
    def update_template(template_id: int):
        return _success(templates.update(template_id, _json_object()))

    @blueprint.post("/templates/<int:template_id>/activate")
    def activate_template(template_id: int):
        return _success(templates.activate(template_id))

    @blueprint.post("/templates/<int:template_id>/deactivate")
    def deactivate_template(template_id: int):
        return _success(templates.deactivate(template_id))

    @blueprint.delete("/templates/<int:template_id>")
    def delete_template(template_id: int):
        deleted = templates.delete(template_id)
        if not deleted:
            raise NotFoundError(f"Template {template_id} não encontrado.")
        return _success({"template_id": template_id, "deleted": True})

    # ------------------------------------------------------------------
    # Geração e edição de mensagens com IA
    # ------------------------------------------------------------------

    @blueprint.post("/leads/<int:lead_id>/messages/generate")
    def generate_lead_message(lead_id: int):
        payload = _json_object(required=False)
        result = ai.generate_message(
            lead_id,
            template_id=payload.get("template_id"),
            objective=payload.get("objective"),
            tone=payload.get("tone"),
            force_refresh=_parse_bool(
                payload.get("force_refresh"), field="force_refresh", default=False
            ),
        )
        return _success(result)

    @blueprint.get("/leads/<int:lead_id>/draft")
    def get_lead_draft(lead_id: int):
        draft = ai.get_draft(lead_id)
        return _success(draft)

    @blueprint.patch("/leads/<int:lead_id>/draft")
    def update_lead_draft(lead_id: int):
        payload = _json_object()
        if "content" not in payload:
            raise ValidationError("O campo 'content' é obrigatório.")
        return _success(ai.update_draft(lead_id, payload["content"]))

    # ------------------------------------------------------------------
    # Preparação e confirmação de contatos pelo WhatsApp
    # ------------------------------------------------------------------

    @blueprint.post("/leads/<int:lead_id>/whatsapp/prepare")
    def prepare_whatsapp_contact(lead_id: int):
        payload = _json_object()
        message = payload.get("message")
        result = whatsapp.build_contact_payload(
            lead_id,
            message,
            draft_id=payload.get("draft_id"),
            include_qr=_parse_bool(
                payload.get("include_qr"), field="include_qr", default=False
            ),
        )
        return _success(result)

    @blueprint.post("/leads/<int:lead_id>/whatsapp/open-requested")
    def record_whatsapp_open(lead_id: int):
        payload = _json_object(required=False)
        return _success(
            whatsapp.record_open_requested(
                lead_id,
                draft_id=payload.get("draft_id"),
                access_method=payload.get("access_method", "browser"),
            ),
            201,
        )

    @blueprint.post("/leads/<int:lead_id>/whatsapp/confirm")
    def confirm_whatsapp_contact(lead_id: int):
        payload = _json_object(required=False)
        metadata = payload.get("metadata") or {}
        if not isinstance(metadata, dict):
            raise ValidationError("metadata deve ser um objeto JSON.")
        return _success(
            whatsapp.confirm_contact(
                lead_id,
                note=payload.get("note"),
                metadata=metadata,
            ),
            201,
        )

    # ------------------------------------------------------------------
    # Jobs de scraping
    # ------------------------------------------------------------------

    @blueprint.get("/scraping/jobs")
    def list_scraping_jobs():
        result = scraping.list_jobs(
            campaign_id=_parse_int(
                request.args.get("campaign_id"), field="campaign_id", default=None
            ),
            status=request.args.get("status") or None,
            page=_parse_int(request.args.get("page"), field="page", default=1),
            per_page=_parse_int(
                request.args.get("per_page"),
                field="per_page",
                default=20,
                maximum=MAX_PAGE_SIZE,
            ),
            sort=request.args.get("sort", "created_at"),
            order=request.args.get("order", "desc"),
        )
        return _success(result)

    @blueprint.post("/scraping/jobs")
    def create_scraping_job():
        payload = _json_object()
        config = payload.get("config")
        if config is not None and not isinstance(config, dict):
            raise ValidationError("config deve ser um objeto JSON.")

        options: dict[str, Any] = {
            "campaign_id": payload.get("campaign_id"),
            "niche": payload.get("niche"),
            "location": payload.get("location"),
        }
        if payload.get("max_results") not in (None, ""):
            options["max_results"] = _parse_int(
                payload.get("max_results"),
                field="max_results",
                minimum=1,
                maximum=10_000,
            )
        if "require_instagram" in payload:
            options["require_instagram"] = _parse_bool(
                payload.get("require_instagram"), field="require_instagram"
            )
        if "include_without_phone" in payload:
            options["include_without_phone"] = _parse_bool(
                payload.get("include_without_phone"), field="include_without_phone"
            )
        for key in ("search_strategy", "source"):
            if key in payload:
                options[key] = payload[key]
        if config is not None:
            options["config"] = config

        job = scraping.create_job(**options)
        return _success(job, 202)

    @blueprint.get("/scraping/jobs/<int:job_id>")
    def get_scraping_job(job_id: int):
        return _success(scraping.get_job(job_id))

    @blueprint.get("/scraping/jobs/<int:job_id>/logs")
    def list_scraping_logs(job_id: int):
        result = scraping.list_logs(
            job_id,
            after_id=_parse_int(
                request.args.get("after_id"), field="after_id", default=0, minimum=0
            ),
            limit=_parse_int(
                request.args.get("limit"), field="limit", default=100, maximum=500
            ),
            level=request.args.get("level") or None,
        )
        return _success(result)

    @blueprint.post("/scraping/jobs/<int:job_id>/cancel")
    def cancel_scraping_job(job_id: int):
        return _success(scraping.request_cancel(job_id))

    @blueprint.post("/scraping/jobs/<int:job_id>/retry")
    def retry_scraping_job(job_id: int):
        return _success(scraping.retry_job(job_id), 202)

    # ------------------------------------------------------------------
    # Dashboard e indicadores
    # ------------------------------------------------------------------

    @blueprint.get("/dashboard")
    def get_dashboard():
        result = dashboard.get_dashboard_data(
            days=_parse_int(
                request.args.get("days"), field="days", default=30, maximum=3650
            ),
            campaign_id=_parse_int(
                request.args.get("campaign_id"), field="campaign_id", default=None
            ),
            activity_limit=_parse_int(
                request.args.get("activity_limit"),
                field="activity_limit",
                default=10,
                maximum=100,
            ),
        )
        return _success(result)

    @blueprint.get("/dashboard/campaigns")
    def get_dashboard_campaigns():
        return _success(
            dashboard.get_campaign_performance(
                include_archived=_parse_bool(
                    request.args.get("include_archived"),
                    field="include_archived",
                    default=True,
                ),
                campaign_id=_parse_int(
                    request.args.get("campaign_id"),
                    field="campaign_id",
                    default=None,
                ),
            )
        )

    @blueprint.get("/dashboard/scraping")
    def get_dashboard_scraping():
        return _success(
            dashboard.get_scraping_performance(
                days=_parse_int(
                    request.args.get("days"), field="days", default=30, maximum=3650
                ),
                campaign_id=_parse_int(
                    request.args.get("campaign_id"),
                    field="campaign_id",
                    default=None,
                ),
            )
        )

    @blueprint.get("/dashboard/activities")
    def get_dashboard_activities():
        return _success(
            dashboard.get_recent_activities(
                limit=_parse_int(
                    request.args.get("limit"),
                    field="limit",
                    default=20,
                    maximum=100,
                ),
                campaign_id=_parse_int(
                    request.args.get("campaign_id"),
                    field="campaign_id",
                    default=None,
                ),
            )
        )

    # ------------------------------------------------------------------
    # Relatórios e exportação
    # ------------------------------------------------------------------

    @blueprint.get("/reports/<string:report_type>")
    def preview_report(report_type: str):
        filters = _report_filters(report_type, request.args)
        return _success(reports.generate_report(report_type, **filters))

    @blueprint.post("/reports/<string:report_type>/export")
    def export_report(report_type: str):
        payload = _json_object(required=False)
        source: Mapping[str, Any] = payload if payload else request.args
        filters = _report_filters(report_type, source)
        output_format = source.get("format", source.get("output_format", "csv"))
        filename = source.get("filename")
        if filename is not None and not isinstance(filename, str):
            raise ValidationError("filename deve ser textual.")

        metadata = reports.export_report(
            report_type,
            output_format=output_format,
            filename=filename,
            **filters,
        )
        file_path = Path(metadata["file_path"]).resolve()
        if not file_path.is_file():
            logger.error("Relatório exportado não encontrado em %s", file_path)
            return _failure("O relatório foi gerado, mas o arquivo não foi localizado.", 500, "export_file_missing")

        mimetype = "text/csv; charset=utf-8" if metadata["format"] == "csv" else "application/json"
        return send_file(
            file_path,
            mimetype=mimetype,
            as_attachment=True,
            download_name=metadata["file_name"],
            max_age=0,
        )

    return blueprint


__all__ = ["create_api_blueprint"]

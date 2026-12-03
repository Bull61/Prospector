"""Ponto de entrada e fábrica da aplicação ProspectorLocal v2.

Responsabilidades:
- criar e configurar a aplicação Flask;
- inicializar o banco SQLite antes de utilizar os serviços;
- construir e compartilhar as instâncias dos serviços;
- registrar a API em ``/api``;
- iniciar e encerrar o worker de scraping com controle de ciclo de vida;
- disponibilizar a interface web em ``/``.

Execução recomendada, a partir da raiz do projeto:
    python -m src.app

Para testes ou integração com outro servidor WSGI:
    from src.app import create_app
    app = create_app(start_worker=False)

Quando ``db_path`` aponta para um banco personalizado, o factory cria apenas o
esquema v2 nesse banco. A migração automática da base legada é realizada pelo
``init_db()`` padrão e não é aplicada a um caminho personalizado.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Optional

from flask import Flask, jsonify, render_template, request

try:
    from config import (
        APP_DEBUG,
        APP_HOST,
        APP_PORT,
        V2_DB_PATH,
        WORKER_POLL_INTERVAL_SECONDS,
        logger as project_logger,
    )
    from src.database import _create_schema, get_db_connection, init_db
    from src.repositories.template_repository import TemplateRepository
    from src.routes.api_routes import create_api_blueprint
    from src.services.ai_service import AIService
    from src.services.campaign_service import CampaignService
    from src.services.dashboard_service import DashboardService
    from src.services.lead_service import LeadService
    from src.services.report_service import ReportService
    from src.services.scraping_service import ScrapingService
    from src.services.scraping_worker import ScrapingWorker
    from src.services.whatsapp_service import WhatsAppService
except ImportError:  # Compatibilidade quando a raiz do projeto está no PYTHONPATH.
    from config import (  # type: ignore
        APP_DEBUG,
        APP_HOST,
        APP_PORT,
        V2_DB_PATH,
        WORKER_POLL_INTERVAL_SECONDS,
        logger as project_logger,
    )
    from database import _create_schema, get_db_connection, init_db  # type: ignore
    from repositories.template_repository import TemplateRepository  # type: ignore
    from routes.api_routes import create_api_blueprint  # type: ignore
    from services.ai_service import AIService  # type: ignore
    from services.campaign_service import CampaignService  # type: ignore
    from services.dashboard_service import DashboardService  # type: ignore
    from services.lead_service import LeadService  # type: ignore
    from services.report_service import ReportService  # type: ignore
    from services.scraping_service import ScrapingService  # type: ignore
    from services.scraping_worker import ScrapingWorker  # type: ignore
    from services.whatsapp_service import WhatsAppService  # type: ignore


PROJECT_ROOT = Path(__file__).resolve().parents[1]
TEMPLATES_DIR = PROJECT_ROOT / "templates"
STATIC_DIR = PROJECT_ROOT / "static"

_DEFAULT_MAX_CONTENT_LENGTH = 2 * 1024 * 1024  # 2 MiB para requisições JSON.


def _initialize_database(db_path: Optional[Path]) -> dict[str, Any]:
    """Inicializa o banco padrão ou cria o esquema em um caminho de teste.

    O caminho padrão passa por ``init_db()``, que também executa a migração
    legada protegida por backup. Para um banco explicitamente informado,
    somente o esquema v2 é criado; isso evita copiar dados da base do usuário
    para um arquivo de teste ou alternativo.
    """
    if db_path is None:
        return init_db()

    _create_schema(db_path)
    return {
        "database": str(db_path),
        "schema_initialized": True,
        "legacy_migration": "not_run_for_custom_database",
    }


def _build_services(db_path: Optional[Path]) -> dict[str, Any]:
    """Cria as dependências compartilhadas pela API e pelo worker."""
    campaigns = CampaignService(db_path=db_path)
    leads = LeadService(db_path=db_path)
    scraping = ScrapingService(db_path=db_path)
    templates = TemplateRepository(db_path=db_path)

    ai = AIService(
        lead_service=leads,
        template_repository=templates,
        interaction_repository=leads.interaction_repository,
    )
    whatsapp = WhatsAppService(lead_service=leads)

    return {
        "campaigns": campaigns,
        "leads": leads,
        "scraping": scraping,
        "templates": templates,
        "ai": ai,
        "whatsapp": whatsapp,
        "dashboard": DashboardService(db_path=db_path),
        "reports": ReportService(db_path=db_path),
    }


def create_app(
    config_overrides: Optional[Mapping[str, Any]] = None,
    *,
    db_path: Optional[str | Path] = None,
    initialize_database: bool = True,
    start_worker: Optional[bool] = None,
) -> Flask:
    """Cria e configura uma instância Flask do ProspectorLocal.

    Args:
        config_overrides: valores opcionais para ``app.config``. São aplicados
            depois das configurações padrão.
        db_path: caminho SQLite opcional. Sem argumento, utiliza ``V2_DB_PATH``.
        initialize_database: quando verdadeiro, inicializa o esquema antes de
            construir os serviços. No banco padrão, executa também a migração
            protegida da base legada.
        start_worker: controla a inicialização do worker. Quando omitido, usa
            ``START_SCRAPING_WORKER`` e não inicia threads em modo TESTING.

    Returns:
        Uma instância Flask pronta para receber requisições.

    Raises:
        TypeError: quando as configurações ou o caminho possuem tipo inválido.
        RuntimeError: quando a inicialização do banco ou do worker falha.
    """
    if config_overrides is not None and not isinstance(config_overrides, Mapping):
        raise TypeError("config_overrides deve ser um mapeamento.")

    if db_path is not None and not isinstance(db_path, (str, Path)):
        raise TypeError("db_path deve ser uma string ou pathlib.Path.")

    resolved_db_path = (
        Path(db_path).expanduser().resolve() if db_path is not None else None
    )

    app = Flask(
        "ProspectorLocal",
        template_folder=str(TEMPLATES_DIR),
        static_folder=str(STATIC_DIR),
        static_url_path="/static",
    )
    app.config.from_mapping(
        SECRET_KEY=os.getenv("FLASK_SECRET_KEY") or os.urandom(32).hex(),
        MAX_CONTENT_LENGTH=_DEFAULT_MAX_CONTENT_LENGTH,
        JSON_SORT_KEYS=False,
        TEMPLATES_AUTO_RELOAD=bool(APP_DEBUG),
        START_SCRAPING_WORKER=True,
        WORKER_POLL_INTERVAL_SECONDS=WORKER_POLL_INTERVAL_SECONDS,
        WORKER_STOP_TIMEOUT_SECONDS=10.0,
        DATABASE_PATH=str(resolved_db_path or V2_DB_PATH),
    )
    if config_overrides:
        app.config.update(dict(config_overrides))

    # Mantém a serialização JSON legível em português nas versões atuais do
    # Flask, sem depender de configurações removidas em versões antigas.
    if hasattr(app, "json") and hasattr(app.json, "ensure_ascii"):
        app.json.ensure_ascii = False

    try:
        if initialize_database:
            migration_report = _initialize_database(resolved_db_path)
            app.extensions["prospector_database_report"] = migration_report
            project_logger.info(
                "Banco do ProspectorLocal inicializado. Resultado: %s",
                migration_report,
            )
        else:
            app.extensions["prospector_database_report"] = {
                "schema_initialized": False,
                "message": "Inicialização do banco desabilitada pelo chamador.",
            }

        services = _build_services(resolved_db_path)
        app.extensions["prospector_services"] = services

        api_blueprint = create_api_blueprint(
            services=services,
            db_path=resolved_db_path,
        )
        app.register_blueprint(api_blueprint, url_prefix="/api")

        worker = ScrapingWorker(
            service=services["scraping"],
            poll_interval=float(app.config["WORKER_POLL_INTERVAL_SECONDS"]),
            recover_on_start=True,
        )
        app.extensions["prospector_worker"] = worker

        should_start_worker = (
            bool(app.config.get("START_SCRAPING_WORKER", True)) and not app.testing
            if start_worker is None
            else bool(start_worker)
        )
        if should_start_worker:
            worker.start()
            project_logger.info("Worker de scraping habilitado no app factory.")
        else:
            project_logger.info("Worker de scraping não iniciado nesta instância.")

    except Exception as exc:
        project_logger.exception("Falha durante a inicialização do ProspectorLocal.")
        raise RuntimeError(
            "Não foi possível inicializar o ProspectorLocal. "
            "Verifique o banco de dados e as dependências da aplicação."
        ) from exc

    # ------------------------------------------------------------------
    # Interface principal
    # ------------------------------------------------------------------

    @app.get("/")
    def index():
        """Renderiza a interface principal instalada em templates/index.html."""
        template_file = TEMPLATES_DIR / "index.html"
        if not template_file.is_file():
            project_logger.warning(
                "Interface não encontrada: %s. A API permanece disponível.",
                template_file,
            )
            return (
                "A API do ProspectorLocal está ativa, mas a interface ainda não "
                "foi instalada. Verifique templates/index.html.",
                503,
                {"Content-Type": "text/plain; charset=utf-8"},
            )
        return render_template("index.html")

    # ------------------------------------------------------------------
    # Saúde da aplicação
    # ------------------------------------------------------------------

    @app.get("/health")
    def health():
        """Verifica a aplicação e a disponibilidade de leitura do SQLite."""
        try:
            with get_db_connection(resolved_db_path) as connection:
                connection.execute("SELECT 1").fetchone()
        except Exception:
            project_logger.exception("Falha na verificação de saúde do banco.")
            return jsonify(
                {
                    "success": False,
                    "status": "degraded",
                    "database": "unavailable",
                }
            ), 503

        current_worker = app.extensions.get("prospector_worker")
        return jsonify(
            {
                "success": True,
                "status": "ok",
                "database": "available",
                "worker": {
                    "running": bool(
                        current_worker and current_worker.is_running
                    ),
                    "active_job_id": (
                        current_worker.active_job_id if current_worker else None
                    ),
                },
            }
        )

    # ------------------------------------------------------------------
    # Respostas de erro globais
    # ------------------------------------------------------------------

    @app.errorhandler(404)
    def handle_not_found(error):
        if request.path.startswith("/api/"):
            return jsonify(
                {
                    "success": False,
                    "error": {
                        "code": "route_not_found",
                        "message": "Endpoint não encontrado.",
                    },
                }
            ), 404
        return error

    @app.after_request
    def add_security_headers(response):
        """Adiciona cabeçalhos básicos sem interferir no frontend local."""
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        if request.path.startswith("/api/") or request.path == "/health":
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    return app


def shutdown_app(app: Flask) -> bool:
    """Solicita o encerramento cooperativo do worker associado à aplicação."""
    worker = app.extensions.get("prospector_worker")
    if worker is None:
        return True

    timeout = float(app.config.get("WORKER_STOP_TIMEOUT_SECONDS", 10.0))
    stopped = worker.stop(timeout=timeout)
    if not stopped:
        project_logger.warning(
            "O worker de scraping não encerrou dentro de %.1f segundos.", timeout
        )
    return stopped


def main() -> None:
    """Inicializa o servidor local e encerra o worker ao sair."""
    app = create_app()
    try:
        app.run(
            host=APP_HOST,
            port=APP_PORT,
            debug=APP_DEBUG,
            threaded=True,
            # O reloader cria outro processo e poderia duplicar o worker.
            use_reloader=False,
        )
    except KeyboardInterrupt:
        project_logger.info("Interrupção solicitada pelo usuário.")
    finally:
        shutdown_app(app)


__all__ = ["create_app", "main", "shutdown_app"]


if __name__ == "__main__":
    main()

"""Ponto de entrada do ProspectorLocal v2.

Este arquivo substitui o antigo app.py da raiz, que implementava rotas e
integrações da versão anterior. A implementação atual fica centralizada em
src.app; aqui mantemos somente a inicialização do servidor local.

Execução recomendada, na raiz do projeto:
    python app.py

Para servidores WSGI, o objeto ``app`` é disponibilizado sem iniciar o worker
automaticamente durante a importação. A execução direta inicia o worker e
encerra-o de forma controlada quando o servidor é interrompido.
"""

from __future__ import annotations

from src.app import (
    APP_DEBUG,
    APP_HOST,
    APP_PORT,
    create_app,
    project_logger,
    shutdown_app,
)


# Objeto WSGI disponível para ferramentas como Flask CLI ou servidores WSGI.
# O worker não é iniciado durante a importação para evitar threads duplicadas
# quando servidores de desenvolvimento ou produção carregam o módulo.
app = create_app(start_worker=False)


def main() -> None:
    """Inicia o worker e executa o servidor Flask local."""
    worker = app.extensions.get("prospector_worker")
    worker_started = False

    try:
        if worker is not None and app.config.get("START_SCRAPING_WORKER", True):
            worker.start()
            worker_started = True
            project_logger.info("Worker de scraping iniciado pelo app.py da raiz.")

        app.run(
            host=APP_HOST,
            port=APP_PORT,
            debug=APP_DEBUG,
            threaded=True,
            # O reloader criaria outro processo e poderia duplicar o worker.
            use_reloader=False,
        )
    except KeyboardInterrupt:
        project_logger.info("Interrupção solicitada pelo usuário.")
    finally:
        if worker_started:
            shutdown_app(app)


if __name__ == "__main__":
    main()


__all__ = ["app", "main"]

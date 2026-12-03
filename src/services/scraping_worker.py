"""Worker local para executar jobs do ProspectorLocal v2 em segundo plano.

O worker reivindica jobs persistidos no SQLite e delega as regras de negócio
à classe ``ScrapingService``. A execução do navegador fica isolada no módulo
``src.prospector``; o worker consome seus resultados como um iterável.

Contrato recomendado para o scraper (implementado na próxima etapa):

    iter_businesses(
        niche, location, max_results,
        config=job["config"],
        should_cancel=callable,
    ) -> Iterable[Mapping[str, Any]]

O argumento ``should_cancel`` deve ser consultado entre páginas/estabelecimentos
para que cancelamentos e encerramentos da aplicação sejam cooperativos.

Compatibilidade temporária:
Se ``iter_businesses`` ainda não existir, o worker chama ``buscar_leads`` da
v1 e converte os campos legados. Esse fallback conserva as limitações do
scraper antigo (incluindo seu limite interno e a filtragem por telefone) e será
removido quando ``src/prospector.py`` for substituído pela implementação v2.

A inicialização da aplicação deve chamar ``init_db()`` antes de iniciar o
worker. Execute somente uma instância deste worker por arquivo SQLite.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, Callable, Optional

try:
    from config import WORKER_POLL_INTERVAL_SECONDS, logger as app_logger
except ImportError:  # Permite execução com src/ diretamente no PYTHONPATH.
    WORKER_POLL_INTERVAL_SECONDS = 1.0
    app_logger = logging.getLogger("ProspectorLocal.worker")

try:
    from src.services.scraping_service import ScrapingService
except ImportError:  # Compatibilidade com src/ no sys.path.
    from services.scraping_service import ScrapingService  # type: ignore


ScraperCallable = Callable[..., Iterable[Mapping[str, Any]]]


class WorkerAlreadyRunningError(RuntimeError):
    """Indica tentativa de iniciar uma segunda thread no mesmo worker."""


class WorkerShutdownRequested(Exception):
    """Sinal interno para interromper o consumo durante o encerramento."""


class ScrapingWorker:
    """Executa sequencialmente jobs pendentes em uma thread local.

    Args:
        service: serviço de scraping. Pode ser injetado em testes.
        scraper: função que retorna um iterável de estabelecimentos. Deve
            aceitar os argumentos nomeados ``niche``, ``location``,
            ``max_results``, ``config`` e ``should_cancel``.
        db_path: banco SQLite utilizado pelo serviço quando ele é criado
            automaticamente.
        poll_interval: intervalo de espera quando não há jobs pendentes.
        recover_on_start: quando verdadeiro, marca como interrompidos jobs
            que permaneceram ativos após o encerramento anterior. Só deve ser
            usado quando esta instância for a única responsável pelo banco.
    """

    def __init__(
        self,
        *,
        service: Optional[ScrapingService] = None,
        scraper: Optional[ScraperCallable] = None,
        db_path: Optional[str | Path] = None,
        poll_interval: float = WORKER_POLL_INTERVAL_SECONDS,
        recover_on_start: bool = True,
    ) -> None:
        if service is not None and db_path is not None:
            raise ValueError("Informe service ou db_path, não ambos.")
        if isinstance(poll_interval, bool) or not isinstance(
            poll_interval, (int, float)
        ) or poll_interval <= 0:
            raise ValueError("poll_interval deve ser um número positivo.")

        self.service = service or ScrapingService(db_path=db_path)
        self.scraper = scraper
        self.poll_interval = float(poll_interval)
        self.recover_on_start = bool(recover_on_start)

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._run_lock = threading.Lock()
        self._lifecycle_lock = threading.RLock()
        self._active_job_id: Optional[int] = None

    # ------------------------------------------------------------------
    # Ciclo de vida da thread
    # ------------------------------------------------------------------

    @property
    def active_job_id(self) -> Optional[int]:
        """ID do job em execução nesta instância, se houver."""
        return self._active_job_id

    @property
    def is_running(self) -> bool:
        """Indica se a thread de polling está ativa."""
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> bool:
        """Inicia o worker uma única vez.

        Retorna ``False`` se a thread já estiver ativa. A recuperação de jobs
        é executada antes de iniciar o polling e falha explicitamente se o
        banco não estiver inicializado.
        """
        with self._lifecycle_lock:
            if self.is_running:
                return False

            if self.recover_on_start:
                recovered = self.service.repository.recover_interrupted_jobs()
                if recovered.get("recovered_running") or recovered.get(
                    "recovered_cancelled"
                ):
                    app_logger.warning(
                        "Recuperação de jobs na inicialização: %s", recovered
                    )

            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="ProspectorLocal-ScrapingWorker",
                daemon=True,
            )
            self._thread.start()
            app_logger.info("Worker de scraping iniciado.")
            return True

    def stop(self, timeout: Optional[float] = 10.0) -> bool:
        """Solicita encerramento cooperativo e aguarda a thread.

        O scraper deve consultar ``should_cancel`` entre operações. Uma
        navegação Playwright já iniciada só termina quando concluir ou atingir
        seu timeout configurado.

        Retorna ``True`` quando a thread encerra dentro do prazo.
        """
        with self._lifecycle_lock:
            thread = self._thread
            if thread is None or not thread.is_alive():
                return True
            self._stop_event.set()

        if thread is threading.current_thread():
            return False

        thread.join(timeout=timeout)
        stopped = not thread.is_alive()
        if stopped:
            app_logger.info("Worker de scraping encerrado.")
        else:
            app_logger.warning(
                "O worker ainda está encerrando; aguarde o timeout do scraper."
            )
        return stopped

    def run_forever(self) -> None:
        """Executa o loop de polling na thread atual.

        Útil para execução supervisionada em processos dedicados e testes.
        Para o uso normal com Flask, prefira ``start()``.
        """
        if self.recover_on_start:
            recovered = self.service.repository.recover_interrupted_jobs()
            app_logger.info("Estado de recuperação do worker: %s", recovered)
        self._stop_event.clear()
        self._run_loop()

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                processed = self.run_once()
            except Exception:
                app_logger.exception("Erro inesperado no loop do worker.")
                processed = False

            if not processed:
                self._stop_event.wait(self.poll_interval)

    # ------------------------------------------------------------------
    # Execução de um job
    # ------------------------------------------------------------------

    def run_once(self) -> bool:
        """Reivindica e processa no máximo um job.

        Retorna ``True`` quando um job foi reivindicado, mesmo que sua
        execução termine com erro. Retorna ``False`` quando não há job
        disponível ou outra chamada já está processando.
        """
        if self._stop_event.is_set():
            return False
        if not self._run_lock.acquire(blocking=False):
            return False

        try:
            job = self.service.repository.claim_next_pending()
            if not job:
                return False
            self._process_job(job)
            return True
        finally:
            self._active_job_id = None
            self._run_lock.release()

    def _process_job(self, job: Mapping[str, Any]) -> None:
        job_id = int(job["id"])
        self._active_job_id = job_id
        self.service.repository.add_log(
            job_id,
            "Worker reivindicou o job e iniciou o processamento.",
            level="INFO",
        )
        app_logger.info("Iniciando job de scraping %s.", job_id)

        candidates: Optional[Iterable[Mapping[str, Any]]] = None
        try:
            should_cancel = self._make_cancel_checker(job_id)
            candidates = self._get_scraper()(
                niche=str(job.get("niche") or ""),
                location=str(job.get("location") or ""),
                max_results=int(job.get("max_results") or 0),
                config=job.get("config") or {},
                should_cancel=should_cancel,
            )

            if candidates is None:
                raise RuntimeError("O scraper não retornou um iterável de resultados.")

            summary = self.service.process_candidates(job_id, candidates)

            # Se o usuário solicitou cancelamento, o status no banco já estará
            # como cancel_requested. finalize_job() o converterá em cancelled.
            if should_cancel() and self._stop_event.is_set():
                self.service.repository.add_log(
                    job_id,
                    "Processamento interrompido pelo encerramento da aplicação.",
                    level="WARNING",
                )
                self.service.finalize_job(
                    job_id,
                    error_message=(
                        "A aplicação foi encerrada durante a coleta. "
                        "Os resultados já persistidos foram preservados."
                    ),
                )
            else:
                self.service.finalize_job(job_id)

            app_logger.info(
                "Job %s concluído. Resumo: %s", job_id, self._safe_summary(summary)
            )

        except Exception as exc:
            message = self._format_error(exc)
            app_logger.exception("Falha durante o job de scraping %s.", job_id)
            try:
                self.service.repository.add_log(
                    job_id,
                    f"Falha durante a coleta: {message}",
                    level="ERROR",
                )
                current = self.service.get_job(job_id)
                if current.get("status") not in {
                    "completed", "partial", "failed", "cancelled"
                }:
                    self.service.fail_job(job_id, message)
            except Exception:
                app_logger.exception(
                    "Não foi possível registrar a falha final do job %s.", job_id
                )
        finally:
            self._close_iterator(candidates)
            self._active_job_id = None

    # ------------------------------------------------------------------
    # Integração com scraper e cancelamento cooperativo
    # ------------------------------------------------------------------

    def _make_cancel_checker(self, job_id: int) -> Callable[[], bool]:
        def should_cancel() -> bool:
            if self._stop_event.is_set():
                return True
            try:
                return self.service.is_cancel_requested(job_id)
            except Exception:
                # Se o job foi removido ou o banco ficou indisponível, parar
                # a navegação é mais seguro do que continuar coletando.
                app_logger.exception(
                    "Não foi possível consultar cancelamento do job %s.", job_id
                )
                return True

        return should_cancel

    def _get_scraper(self) -> ScraperCallable:
        if self.scraper is not None:
            return self.scraper
        return self._default_scraper

    @staticmethod
    def _default_scraper(
        *,
        niche: str,
        location: str,
        max_results: int,
        config: Mapping[str, Any],
        should_cancel: Callable[[], bool],
    ) -> Iterable[Mapping[str, Any]]:
        """Carrega o scraper v2; usa a função v1 apenas como fallback.

        A versão v2 de ``src.prospector`` deverá expor ``iter_businesses``.
        Esse método será escolhido automaticamente quando estiver disponível.
        """
        try:
            from src import prospector  # type: ignore
        except ImportError:
            import prospector  # type: ignore

        iterator = getattr(prospector, "iter_businesses", None)
        if callable(iterator):
            return iterator(
                niche=niche,
                location=location,
                max_results=max_results,
                config=dict(config),
                should_cancel=should_cancel,
            )

        legacy_scraper = getattr(prospector, "buscar_leads", None)
        if not callable(legacy_scraper):
            raise RuntimeError(
                "O módulo src.prospector não disponibiliza iter_businesses "
                "nem buscar_leads."
            )

        app_logger.warning(
            "Scraper v2 ainda indisponível: usando fallback v1. "
            "O fallback mantém as limitações do código antigo até a atualização "
            "de src/prospector.py."
        )
        legacy_results = legacy_scraper(niche, location)

        def adapt_legacy() -> Iterable[Mapping[str, Any]]:
            emitted = 0
            for item in legacy_results or []:
                if should_cancel() or emitted >= max_results:
                    break
                if not isinstance(item, Mapping):
                    continue
                name = (
                    item.get("name")
                    or item.get("nome_negocio")
                    or item.get("business_name")
                )
                if not name:
                    continue
                yield {
                    "name": name,
                    "category": item.get("category") or niche,
                    "address": item.get("address") or location,
                    "phone_raw": (
                        item.get("phone_raw")
                        or item.get("phone")
                        or item.get("telefone")
                    ),
                    "instagram_handle": (
                        item.get("instagram_handle")
                        or item.get("instagram")
                    ),
                    "instagram_url": item.get("instagram_url"),
                    "website_url": item.get("website_url"),
                    "google_maps_url": item.get("google_maps_url"),
                    "google_place_id": item.get("google_place_id"),
                    "source": "google_maps",
                }
                emitted += 1

        return adapt_legacy()

    @staticmethod
    def _close_iterator(candidates: Any) -> None:
        """Fecha generators para liberar páginas/contextos do Playwright."""
        close = getattr(candidates, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                app_logger.exception("Erro ao fechar o iterador do scraper.")

    @staticmethod
    def _format_error(exc: Exception) -> str:
        message = " ".join(str(exc).split())
        if not message:
            message = exc.__class__.__name__
        return f"{exc.__class__.__name__}: {message}"[:4000]

    @staticmethod
    def _safe_summary(summary: Any) -> dict[str, Any]:
        if not isinstance(summary, Mapping):
            return {"result": "summary_unavailable"}
        return {
            key: summary.get(key)
            for key in (
                "processed",
                "inserted",
                "duplicates",
                "enriched",
                "filtered",
                "review_required",
                "errors",
                "cancelled",
            )
        }


__all__ = ["ScrapingWorker", "WorkerAlreadyRunningError", "WorkerShutdownRequested"]

"""Geração e exportação de relatórios gerenciais do ProspectorLocal v2.

O serviço centraliza consultas de relatório e conversão dos resultados para
CSV ou JSON. Ele não renderiza HTML, não inicializa o banco e não modifica
registros de campanhas, leads ou coletas.

Tipos de relatório disponíveis:
    - leads: lista detalhada de leads;
    - campaigns: resumo de desempenho por campanha;
    - scraping_jobs: histórico e produtividade das coletas;
    - activities: histórico de interações registradas.

Exemplo:
    reports = ReportService()
    report = reports.generate_report(
        "leads", campaign_id=1, status="novo", date_from="2026-01-01"
    )
    export = reports.export_report(
        "campaigns", output_format="csv", include_archived=False
    )

Os arquivos são gravados por padrão em ``exports/`` na raiz do projeto.
É possível informar outro diretório por meio de ``export_dir``.
"""

from __future__ import annotations

import csv
import json
import os
import re
import tempfile
from datetime import date
from pathlib import Path
from typing import Any, Optional

try:
    from src.database import (
        VALID_CAMPAIGN_STATUSES,
        VALID_JOB_STATUSES,
        VALID_LEAD_STATUSES,
        NotFoundError,
        ValidationError,
        get_db_connection,
        utc_now,
    )
except ImportError:  # Compatibilidade quando src/ estiver diretamente no sys.path.
    from database import (  # type: ignore
        VALID_CAMPAIGN_STATUSES,
        VALID_JOB_STATUSES,
        VALID_LEAD_STATUSES,
        NotFoundError,
        ValidationError,
        get_db_connection,
        utc_now,
    )


REPORT_TYPES = {"leads", "campaigns", "scraping_jobs", "activities"}
REPORT_FORMATS = {"csv", "json"}
DEFAULT_LIMIT = 10_000
MAX_LIMIT = 50_000


class ReportService:
    """Consulta e exporta dados operacionais em formatos portáveis.

    Args:
        db_path: caminho opcional para um banco SQLite específico, útil em
            testes ou para trabalhar com uma cópia da base.
        export_dir: diretório de destino dos arquivos. Quando omitido, usa a
            pasta ``exports`` na raiz do projeto.
    """

    def __init__(
        self,
        db_path: Optional[str | Path] = None,
        export_dir: Optional[str | Path] = None,
    ) -> None:
        self.db_path = Path(db_path).expanduser() if db_path else None
        project_root = Path(__file__).resolve().parents[2]
        self.export_dir = (
            Path(export_dir).expanduser()
            if export_dir is not None
            else project_root / "exports"
        )

    def _connect(self):
        return get_db_connection(self.db_path)

    @staticmethod
    def _validate_report_type(report_type: Any) -> str:
        if not isinstance(report_type, str):
            raise ValidationError("Tipo de relatório inválido.")
        normalized = report_type.strip().casefold().replace("-", "_").replace(" ", "_")
        aliases = {
            "lead": "leads",
            "campaign": "campaigns",
            "scraping": "scraping_jobs",
            "jobs": "scraping_jobs",
            "activities_history": "activities",
            "activity": "activities",
        }
        normalized = aliases.get(normalized, normalized)
        if normalized not in REPORT_TYPES:
            available = ", ".join(sorted(REPORT_TYPES))
            raise ValidationError(
                f"Tipo de relatório não suportado. Tipos disponíveis: {available}."
            )
        return normalized

    @staticmethod
    def _validate_campaign_id(campaign_id: Any) -> Optional[int]:
        if campaign_id is None or campaign_id == "":
            return None
        if isinstance(campaign_id, bool):
            raise ValidationError("O identificador da campanha deve ser um inteiro positivo.")
        try:
            parsed = int(campaign_id)
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                "O identificador da campanha deve ser um inteiro positivo."
            ) from exc
        if parsed <= 0 or str(parsed) != str(campaign_id).strip():
            # Permite valores numéricos int e strings inteiras, mas rejeita 1.0,
            # valores fracionários, zero e números negativos.
            if not isinstance(campaign_id, int) or parsed <= 0:
                raise ValidationError(
                    "O identificador da campanha deve ser um inteiro positivo."
                )
        return parsed

    @staticmethod
    def _validate_positive_id(value: Any, *, field: str) -> int:
        if isinstance(value, bool):
            raise ValidationError(f"O campo '{field}' deve ser um inteiro positivo.")
        try:
            parsed = int(value)
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                f"O campo '{field}' deve ser um inteiro positivo."
            ) from exc
        if parsed <= 0 or (isinstance(value, float) and not value.is_integer()):
            raise ValidationError(f"O campo '{field}' deve ser um inteiro positivo.")
        if isinstance(value, str) and str(parsed) != value.strip():
            raise ValidationError(f"O campo '{field}' deve ser um inteiro positivo.")
        return parsed

    @staticmethod
    def _validate_limit(limit: Any = DEFAULT_LIMIT) -> int:
        if isinstance(limit, bool):
            raise ValidationError("O limite do relatório deve ser um número inteiro.")
        try:
            parsed = int(limit)
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                "O limite do relatório deve ser um número inteiro."
            ) from exc
        if isinstance(limit, float) and not limit.is_integer():
            raise ValidationError("O limite do relatório deve ser um número inteiro.")
        if not 1 <= parsed <= MAX_LIMIT:
            raise ValidationError(
                f"O limite deve estar entre 1 e {MAX_LIMIT} registros."
            )
        return parsed

    @staticmethod
    def _validate_date(value: Any, *, field: str) -> Optional[str]:
        if value is None or value == "":
            return None
        if not isinstance(value, str):
            raise ValidationError(f"O campo '{field}' deve usar o formato AAAA-MM-DD.")
        try:
            parsed = date.fromisoformat(value.strip())
        except ValueError as exc:
            raise ValidationError(
                f"O campo '{field}' deve usar uma data válida no formato AAAA-MM-DD."
            ) from exc
        if parsed.isoformat() != value.strip():
            raise ValidationError(f"O campo '{field}' deve usar o formato AAAA-MM-DD.")
        return parsed.isoformat()

    @classmethod
    def _validate_date_range(
        cls,
        date_from: Any = None,
        date_to: Any = None,
    ) -> tuple[Optional[str], Optional[str]]:
        start = cls._validate_date(date_from, field="date_from")
        end = cls._validate_date(date_to, field="date_to")
        if start and end and start > end:
            raise ValidationError("A data inicial não pode ser posterior à data final.")
        return start, end

    @staticmethod
    def _validate_choice(value: Any, *, field: str, choices: set[str]) -> Optional[str]:
        if value is None or value == "":
            return None
        if not isinstance(value, str):
            raise ValidationError(f"Filtro '{field}' inválido.")
        normalized = value.strip()
        if normalized not in choices:
            options = ", ".join(sorted(choices))
            raise ValidationError(f"Filtro '{field}' inválido. Opções: {options}.")
        return normalized

    @staticmethod
    def _validate_bool(value: Any, *, field: str) -> bool:
        if not isinstance(value, bool):
            raise ValidationError(f"O campo '{field}' deve ser verdadeiro ou falso.")
        return value

    @staticmethod
    def _ensure_campaign_exists(connection: Any, campaign_id: Optional[int]) -> None:
        if campaign_id is None:
            return
        row = connection.execute(
            "SELECT id FROM campaigns WHERE id = ?", (campaign_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError("Campanha não encontrada.")

    @staticmethod
    def _date_conditions(
        column: str,
        date_from: Optional[str],
        date_to: Optional[str],
    ) -> tuple[list[str], list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if date_from:
            clauses.append(f"substr({column}, 1, 10) >= ?")
            params.append(date_from)
        if date_to:
            clauses.append(f"substr({column}, 1, 10) <= ?")
            params.append(date_to)
        return clauses, params

    @staticmethod
    def _make_payload(
        report_type: str,
        filters: dict[str, Any],
        rows: list[dict[str, Any]],
        columns: list[str],
    ) -> dict[str, Any]:
        return {
            "report_type": report_type,
            "generated_at": utc_now(),
            "filters": filters,
            "row_count": len(rows),
            "columns": columns,
            "rows": rows,
        }

    def build_leads_report(
        self,
        *,
        campaign_id: Any = None,
        status: Any = None,
        date_from: Any = None,
        date_to: Any = None,
        search: Optional[str] = None,
        limit: Any = DEFAULT_LIMIT,
    ) -> dict[str, Any]:
        """Gera relatório detalhado de leads, com filtros opcionais."""
        campaign = self._validate_campaign_id(campaign_id)
        lead_status = self._validate_choice(
            status, field="status", choices=VALID_LEAD_STATUSES
        )
        start, end = self._validate_date_range(date_from, date_to)
        max_rows = self._validate_limit(limit)
        search_text = str(search).strip() if search is not None else ""
        if len(search_text) > 200:
            raise ValidationError("O filtro de pesquisa deve ter no máximo 200 caracteres.")

        clauses: list[str] = []
        params: list[Any] = []
        if campaign is not None:
            clauses.append("l.campaign_id = ?")
            params.append(campaign)
        if lead_status:
            clauses.append("l.status = ?")
            params.append(lead_status)
        date_clauses, date_params = self._date_conditions("l.created_at", start, end)
        clauses.extend(date_clauses)
        params.extend(date_params)
        if search_text:
            clauses.append(
                "(l.name LIKE ? OR l.category LIKE ? OR l.address LIKE ? "
                "OR l.instagram_handle LIKE ? OR l.phone_raw LIKE ?)"
            )
            escaped = (
                search_text.replace("!", "!!")
                .replace("%", "!%")
                .replace("_", "!_")
            )
            pattern = f"%{escaped}%"
            params.extend([pattern] * 5)
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        params.append(max_rows)

        columns = [
            "id", "campaign_id", "campaign_name", "name", "category", "address",
            "phone_raw", "phone_e164", "instagram_handle", "instagram_url",
            "website_url", "status", "source", "scraped_at", "contacted_at",
            "first_contacted_at", "follow_up_at", "created_at", "updated_at", "notes",
        ]
        with self._connect() as connection:
            self._ensure_campaign_exists(connection, campaign)
            rows = connection.execute(
                """SELECT
                       l.id, l.campaign_id, c.name AS campaign_name, l.name,
                       l.category, l.address, l.phone_raw, l.phone_e164,
                       l.instagram_handle, l.instagram_url, l.website_url,
                       l.status, l.source, l.scraped_at, l.contacted_at,
                       l.first_contacted_at, l.follow_up_at, l.created_at,
                       l.updated_at, l.notes
                   FROM leads l
                   JOIN campaigns c ON c.id = l.campaign_id
                   """ + where + " ORDER BY l.created_at DESC, l.id DESC LIMIT ?",
                params,
            ).fetchall()

        return self._make_payload(
            "leads",
            {
                "campaign_id": campaign,
                "status": lead_status,
                "date_from": start,
                "date_to": end,
                "search": search_text or None,
                "limit": max_rows,
            },
            [dict(row) for row in rows],
            columns,
        )

    def build_campaigns_report(
        self,
        *,
        campaign_id: Any = None,
        include_archived: bool = True,
        lead_date_from: Any = None,
        lead_date_to: Any = None,
    ) -> dict[str, Any]:
        """Gera resumo de volume, funil e qualidade de dados por campanha.

        ``lead_date_from`` e ``lead_date_to`` limitam os leads contabilizados,
        não a data de criação da campanha. Assim, campanhas sem leads no
        período continuam aparecendo com métricas zeradas.
        """
        campaign = self._validate_campaign_id(campaign_id)
        archived = self._validate_bool(include_archived, field="include_archived")
        start, end = self._validate_date_range(lead_date_from, lead_date_to)

        lead_join_clauses = ["l.campaign_id = c.id"]
        lead_params: list[Any] = []
        date_clauses, date_params = self._date_conditions("l.created_at", start, end)
        lead_join_clauses.extend(date_clauses)
        lead_params.extend(date_params)

        campaign_clauses: list[str] = []
        campaign_params: list[Any] = []
        if not archived:
            campaign_clauses.append("c.status = 'active'")
        if campaign is not None:
            campaign_clauses.append("c.id = ?")
            campaign_params.append(campaign)
        where = (
            "WHERE " + " AND ".join(campaign_clauses)
            if campaign_clauses
            else ""
        )

        columns = [
            "id", "name", "niche", "location", "status", "created_at",
            "total_leads", "new_leads", "qualified", "contacted", "replied",
            "meetings", "converted", "lost", "with_instagram", "with_phone",
            "conversion_rate", "instagram_rate", "phone_rate",
        ]
        with self._connect() as connection:
            self._ensure_campaign_exists(connection, campaign)
            rows = connection.execute(
                """SELECT
                       c.id, c.name, c.niche, c.location, c.status, c.created_at,
                       COUNT(l.id) AS total_leads,
                       COALESCE(SUM(CASE WHEN l.status = 'novo' THEN 1 ELSE 0 END), 0)
                           AS new_leads,
                       COALESCE(SUM(CASE WHEN l.status = 'qualificado' THEN 1 ELSE 0 END), 0)
                           AS qualified,
                       COALESCE(SUM(CASE WHEN l.status IN (
                           'contatado', 'respondeu', 'reuniao_agendada',
                           'convertido', 'perdido'
                       ) THEN 1 ELSE 0 END), 0) AS contacted,
                       COALESCE(SUM(CASE WHEN l.status = 'respondeu' THEN 1 ELSE 0 END), 0)
                           AS replied,
                       COALESCE(SUM(CASE WHEN l.status = 'reuniao_agendada' THEN 1 ELSE 0 END), 0)
                           AS meetings,
                       COALESCE(SUM(CASE WHEN l.status = 'convertido' THEN 1 ELSE 0 END), 0)
                           AS converted,
                       COALESCE(SUM(CASE WHEN l.status = 'perdido' THEN 1 ELSE 0 END), 0)
                           AS lost,
                       COALESCE(SUM(CASE WHEN COALESCE(l.instagram_handle, '') <> ''
                                              OR COALESCE(l.instagram_url, '') <> ''
                                         THEN 1 ELSE 0 END), 0) AS with_instagram,
                       COALESCE(SUM(CASE WHEN COALESCE(l.phone_e164, '') <> ''
                                         THEN 1 ELSE 0 END), 0) AS with_phone
                   FROM campaigns c
                   LEFT JOIN leads l ON """ + " AND ".join(lead_join_clauses)
                + " " + where + " GROUP BY c.id ORDER BY total_leads DESC, c.id DESC",
                [*lead_params, *campaign_params],
            ).fetchall()

        result_rows: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            total = int(item.get("total_leads") or 0)
            for field in (
                "new_leads", "qualified", "contacted", "replied", "meetings",
                "converted", "lost", "with_instagram", "with_phone",
            ):
                item[field] = int(item.get(field) or 0)
            item["total_leads"] = total
            item["conversion_rate"] = self._percentage(item["converted"], total)
            item["instagram_rate"] = self._percentage(item["with_instagram"], total)
            item["phone_rate"] = self._percentage(item["with_phone"], total)
            result_rows.append(item)

        return self._make_payload(
            "campaigns",
            {
                "campaign_id": campaign,
                "include_archived": archived,
                "lead_date_from": start,
                "lead_date_to": end,
            },
            result_rows,
            columns,
        )

    def build_scraping_report(
        self,
        *,
        campaign_id: Any = None,
        status: Any = None,
        date_from: Any = None,
        date_to: Any = None,
        limit: Any = DEFAULT_LIMIT,
    ) -> dict[str, Any]:
        """Gera relatório de jobs de coleta e seus principais contadores."""
        campaign = self._validate_campaign_id(campaign_id)
        job_status = self._validate_choice(
            status, field="status", choices=VALID_JOB_STATUSES
        )
        start, end = self._validate_date_range(date_from, date_to)
        max_rows = self._validate_limit(limit)

        clauses: list[str] = []
        params: list[Any] = []
        if campaign is not None:
            clauses.append("j.campaign_id = ?")
            params.append(campaign)
        if job_status:
            clauses.append("j.status = ?")
            params.append(job_status)
        date_clauses, date_params = self._date_conditions("j.created_at", start, end)
        clauses.extend(date_clauses)
        params.extend(date_params)
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        params.append(max_rows)

        columns = [
            "id", "campaign_id", "campaign_name", "niche", "location", "status",
            "max_results", "processed_count", "inserted_count", "duplicate_count",
            "updated_count", "error_count", "with_instagram_count",
            "without_instagram_count", "with_phone_count", "progress_percent",
            "current_step", "error_message", "created_at", "started_at", "finished_at",
        ]
        with self._connect() as connection:
            self._ensure_campaign_exists(connection, campaign)
            rows = connection.execute(
                """SELECT
                       j.id, j.campaign_id, c.name AS campaign_name, j.niche,
                       j.location, j.status, j.max_results, j.processed_count,
                       j.inserted_count, j.duplicate_count, j.updated_count,
                       j.error_count, j.with_instagram_count,
                       j.without_instagram_count, j.with_phone_count,
                       j.progress_percent, j.current_step, j.error_message,
                       j.created_at, j.started_at, j.finished_at
                   FROM scraping_jobs j
                   JOIN campaigns c ON c.id = j.campaign_id
                   """ + where + " ORDER BY j.created_at DESC, j.id DESC LIMIT ?",
                params,
            ).fetchall()

        return self._make_payload(
            "scraping_jobs",
            {
                "campaign_id": campaign,
                "status": job_status,
                "date_from": start,
                "date_to": end,
                "limit": max_rows,
            },
            [dict(row) for row in rows],
            columns,
        )

    def build_activities_report(
        self,
        *,
        campaign_id: Any = None,
        lead_id: Any = None,
        interaction_type: Optional[str] = None,
        date_from: Any = None,
        date_to: Any = None,
        limit: Any = DEFAULT_LIMIT,
    ) -> dict[str, Any]:
        """Gera histórico de interações, associado ao respectivo lead e campanha."""
        campaign = self._validate_campaign_id(campaign_id)
        parsed_lead_id = (
            self._validate_positive_id(lead_id, field="lead_id")
            if lead_id not in (None, "")
            else None
        )
        start, end = self._validate_date_range(date_from, date_to)
        max_rows = self._validate_limit(limit)
        event_type = str(interaction_type).strip() if interaction_type is not None else ""
        if len(event_type) > 100:
            raise ValidationError("O tipo de interação deve ter no máximo 100 caracteres.")

        clauses: list[str] = []
        params: list[Any] = []
        if campaign is not None:
            clauses.append("l.campaign_id = ?")
            params.append(campaign)
        if parsed_lead_id is not None:
            clauses.append("i.lead_id = ?")
            params.append(parsed_lead_id)
        if event_type:
            clauses.append("i.type = ?")
            params.append(event_type)
        date_clauses, date_params = self._date_conditions("i.created_at", start, end)
        clauses.extend(date_clauses)
        params.extend(date_params)
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        params.append(max_rows)

        columns = [
            "id", "lead_id", "lead_name", "campaign_id", "campaign_name", "type",
            "content", "metadata_json", "created_at",
        ]
        with self._connect() as connection:
            self._ensure_campaign_exists(connection, campaign)
            rows = connection.execute(
                """SELECT
                       i.id, i.lead_id, l.name AS lead_name, l.campaign_id,
                       c.name AS campaign_name, i.type, i.content,
                       i.metadata_json, i.created_at
                   FROM interactions i
                   JOIN leads l ON l.id = i.lead_id
                   JOIN campaigns c ON c.id = l.campaign_id
                   """ + where + " ORDER BY i.created_at DESC, i.id DESC LIMIT ?",
                params,
            ).fetchall()

        result_rows = []
        for row in rows:
            item = dict(row)
            try:
                metadata = json.loads(item.get("metadata_json") or "{}")
            except (TypeError, ValueError):
                metadata = {}
            item["metadata"] = metadata
            result_rows.append(item)

        return self._make_payload(
            "activities",
            {
                "campaign_id": campaign,
                "lead_id": parsed_lead_id,
                "interaction_type": event_type or None,
                "date_from": start,
                "date_to": end,
                "limit": max_rows,
            },
            result_rows,
            [*columns, "metadata"],
        )

    def generate_report(self, report_type: Any, **filters: Any) -> dict[str, Any]:
        """Gera um relatório estruturado sem gravá-lo em disco.

        ``report_type`` aceita ``leads``, ``campaigns``, ``scraping_jobs`` e
        ``activities``. Os filtros aceitos dependem do tipo selecionado e são
        documentados nos respectivos métodos ``build_*_report``.
        """
        normalized = self._validate_report_type(report_type)
        builders = {
            "leads": self.build_leads_report,
            "campaigns": self.build_campaigns_report,
            "scraping_jobs": self.build_scraping_report,
            "activities": self.build_activities_report,
        }
        return builders[normalized](**filters)

    @staticmethod
    def _percentage(numerator: int, denominator: int) -> float:
        if denominator <= 0:
            return 0.0
        return round((numerator / denominator) * 100, 2)

    @staticmethod
    def _csv_value(value: Any) -> Any:
        """Serializa estruturas e neutraliza fórmulas em células textuais."""
        if value is None:
            return ""
        if isinstance(value, (dict, list, tuple)):
            value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")):
            return "'" + value
        return value

    @classmethod
    def to_csv(cls, report: dict[str, Any]) -> str:
        """Converte um payload gerado pelo serviço em CSV compatível com Excel."""
        if not isinstance(report, dict) or not isinstance(report.get("rows"), list):
            raise ValidationError("O conteúdo do relatório é inválido.")
        columns = report.get("columns")
        if not isinstance(columns, list) or not all(isinstance(c, str) for c in columns):
            raise ValidationError("As colunas do relatório são inválidas.")

        from io import StringIO

        output = StringIO(newline="")
        writer = csv.DictWriter(
            output,
            fieldnames=columns,
            extrasaction="ignore",
            lineterminator="\n",
        )
        writer.writeheader()
        for row in report["rows"]:
            if not isinstance(row, dict):
                raise ValidationError("Uma linha do relatório possui formato inválido.")
            writer.writerow({key: cls._csv_value(row.get(key)) for key in columns})
        return output.getvalue()

    @staticmethod
    def to_json(report: dict[str, Any]) -> str:
        """Converte um payload do serviço em JSON legível e UTF-8."""
        if not isinstance(report, dict):
            raise ValidationError("O conteúdo do relatório é inválido.")
        try:
            return json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n"
        except (TypeError, ValueError) as exc:
            raise ValidationError("Não foi possível serializar o relatório em JSON.") from exc

    @staticmethod
    def _safe_filename(filename: Optional[str], *, report_type: str, extension: str) -> str:
        if filename is None or not str(filename).strip():
            stamp = date.today().strftime("%Y%m%d")
            return f"{report_type}_{stamp}.{extension}"

        raw = str(filename).strip()
        if Path(raw).name != raw or "/" in raw or "\\" in raw or raw in {".", ".."}:
            raise ValidationError("Informe apenas o nome do arquivo, sem diretórios.")
        raw = re.sub(r"[^A-Za-z0-9._-]+", "_", raw).strip("._")
        if not raw:
            raise ValidationError("O nome do arquivo informado é inválido.")
        stem = Path(raw).stem
        if not stem or stem in {".", ".."}:
            raise ValidationError("O nome do arquivo informado é inválido.")
        return f"{stem}.{extension}"

    def export_report(
        self,
        report_type: Any,
        *,
        output_format: str = "csv",
        filename: Optional[str] = None,
        **filters: Any,
    ) -> dict[str, Any]:
        """Gera e grava um relatório em CSV ou JSON de forma atômica.

        Retorna metadados do arquivo e do relatório; não retorna o conteúdo
        integral para evitar duplicar grandes conjuntos de dados na resposta.
        """
        normalized_type = self._validate_report_type(report_type)
        if not isinstance(output_format, str):
            raise ValidationError("Formato de exportação inválido.")
        extension = output_format.strip().casefold()
        if extension not in REPORT_FORMATS:
            raise ValidationError("Formato de exportação deve ser 'csv' ou 'json'.")

        report = self.generate_report(normalized_type, **filters)
        content = self.to_csv(report) if extension == "csv" else self.to_json(report)
        target_name = self._safe_filename(
            filename, report_type=normalized_type, extension=extension
        )
        target_dir = self.export_dir.resolve()
        target_dir.mkdir(parents=True, exist_ok=True)
        target_path = (target_dir / target_name).resolve()
        if target_path.parent != target_dir:
            raise ValidationError("O caminho de exportação informado não é permitido.")

        temporary_path: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8-sig" if extension == "csv" else "utf-8",
                newline="" if extension == "csv" else None,
                prefix=f".{target_path.stem}_",
                suffix=".tmp",
                dir=target_dir,
                delete=False,
            ) as handle:
                temporary_path = Path(handle.name)
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_path, target_path)
            temporary_path = None
        except OSError as exc:
            raise RuntimeError(f"Não foi possível gravar o relatório: {exc}") from exc
        finally:
            if temporary_path is not None:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError:
                    pass

        return {
            "success": True,
            "report_type": normalized_type,
            "format": extension,
            "file_name": target_path.name,
            "file_path": str(target_path),
            "row_count": report["row_count"],
            "generated_at": report["generated_at"],
            "filters": report["filters"],
            "size_bytes": target_path.stat().st_size,
        }


__all__ = ["ReportService", "REPORT_TYPES", "REPORT_FORMATS"]

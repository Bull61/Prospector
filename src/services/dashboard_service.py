"""Serviço de indicadores e consultas consolidadas do dashboard.

Responsabilidades:
- consolidar indicadores históricos de leads;
- calcular indicadores do período selecionado;
- apresentar a distribuição atual do funil;
- comparar campanhas;
- medir produtividade das coletas;
- disponibilizar o histórico recente de atividades.

O módulo consulta exclusivamente as tabelas e colunas definidas em
``src.database``. Não inicializa o banco: a aplicação deve executar
``init_db()`` antes de utilizar o serviço.

Exemplo:
    dashboard = DashboardService()
    payload = dashboard.get_dashboard_data(days=30)

Compatibilidade:
    Os métodos ``get_overview``, ``get_campaign_performance``,
    ``get_scraping_performance``, ``get_recent_activities`` e
    ``get_dashboard_data`` mantêm os nomes e os principais campos da versão
    anterior. Novos campos são aditivos.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Optional

try:
    from src.database import (
        VALID_LEAD_STATUSES,
        NotFoundError,
        ValidationError,
        get_db_connection,
    )
except ImportError:  # Compatibilidade quando src/ está diretamente no sys.path.
    from database import (  # type: ignore
        VALID_LEAD_STATUSES,
        NotFoundError,
        ValidationError,
        get_db_connection,
    )


_CONTACTED_STATUSES = (
    "contatado",
    "respondeu",
    "reuniao_agendada",
    "convertido",
    "perdido",
)
_TERMINAL_JOB_STATUSES = ("completed", "partial", "failed", "cancelled")
_MAX_DAYS = 366
_MAX_ACTIVITY_LIMIT = 100


class DashboardService:
    """Consulta e calcula métricas para o painel de gestão.

    Args:
        db_path: caminho opcional para um banco SQLite específico. É útil
            principalmente em testes. Sem esse argumento, utiliza o banco
            configurado em ``src.database``.

    Semântica das métricas:
        - ``totals`` e ``rates`` em ``get_overview`` são históricos, ou seja,
          consideram todos os leads da campanha (ou de todas as campanhas).
        - ``period_totals`` e ``daily_leads`` consideram somente os leads
          criados dentro da janela solicitada.
        - os indicadores de scraping consideram jobs criados nessa janela.
        - a comparação de campanhas é histórica e não é limitada por ``days``.
    """

    def __init__(self, db_path: Optional[str | Path] = None) -> None:
        self.db_path = Path(db_path).expanduser() if db_path else None

    def _connect(self):
        """Abre conexão usando a configuração central do banco."""
        return get_db_connection(self.db_path)

    @staticmethod
    def _to_integer(value: Any, *, field: str) -> int:
        """Converte inteiros sem aceitar booleanos ou valores fracionários."""
        if isinstance(value, bool):
            raise ValidationError(f"O campo '{field}' deve ser um número inteiro.")

        if isinstance(value, int):
            return value

        if isinstance(value, float):
            if not value.is_integer():
                raise ValidationError(
                    f"O campo '{field}' deve ser um número inteiro."
                )
            return int(value)

        try:
            raw_value = str(value).strip()
            if not raw_value:
                raise ValueError
            return int(raw_value)
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                f"O campo '{field}' deve ser um número inteiro."
            ) from exc

    @classmethod
    def _validate_days(cls, days: Any) -> int:
        parsed = cls._to_integer(days, field="days")
        if not 1 <= parsed <= _MAX_DAYS:
            raise ValidationError(
                f"O período deve estar entre 1 e {_MAX_DAYS} dias."
            )
        return parsed

    @classmethod
    def _validate_campaign_id(cls, campaign_id: Any) -> int:
        parsed = cls._to_integer(campaign_id, field="campaign_id")
        if parsed <= 0:
            raise ValidationError(
                "O identificador da campanha deve ser um inteiro positivo."
            )
        return parsed

    @classmethod
    def _validate_activity_limit(cls, limit: Any) -> int:
        parsed = cls._to_integer(limit, field="limit")
        if not 1 <= parsed <= _MAX_ACTIVITY_LIMIT:
            raise ValidationError(
                f"O limite de atividades deve estar entre 1 e {_MAX_ACTIVITY_LIMIT}."
            )
        return parsed

    @staticmethod
    def _percentage(numerator: int, denominator: int) -> float:
        """Calcula percentual com duas casas e protege contra divisão por zero."""
        if denominator <= 0:
            return 0.0
        return round((numerator / denominator) * 100, 2)

    @staticmethod
    def _date_range(days: int) -> tuple[str, str]:
        """Retorna intervalo inclusivo, usando a data local da máquina."""
        end = date.today()
        start = end - timedelta(days=days - 1)
        return start.isoformat(), end.isoformat()

    @staticmethod
    def _date_series(start_date: str, end_date: str) -> list[str]:
        """Gera todas as datas do intervalo para que gráficos não tenham lacunas."""
        start = date.fromisoformat(start_date)
        end = date.fromisoformat(end_date)
        result: list[str] = []
        current = start
        while current <= end:
            result.append(current.isoformat())
            current += timedelta(days=1)
        return result

    @staticmethod
    def _campaign_filter(
        campaign_id: Optional[int], *, column: str = "campaign_id"
    ) -> tuple[str, list[Any]]:
        if campaign_id is None:
            return "", []
        return f" AND {column} = ?", [campaign_id]

    @staticmethod
    def _ensure_campaign_exists(connection: Any, campaign_id: Optional[int]) -> None:
        """Evita retornar métricas zeradas para um identificador inexistente."""
        if campaign_id is None:
            return
        row = connection.execute(
            "SELECT id FROM campaigns WHERE id = ?", (campaign_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError("Campanha não encontrada.")

    @staticmethod
    def _status_counts(rows: Any) -> dict[str, int]:
        counts = {status: 0 for status in sorted(VALID_LEAD_STATUSES)}
        for row in rows:
            counts[str(row["status"])] = int(row["amount"] or 0)
        return counts

    def get_overview(
        self,
        *,
        days: int = 30,
        campaign_id: Optional[int] = None,
    ) -> dict[str, Any]:
        """Retorna KPIs históricos, métricas do período e série diária.

        ``contact`` considera leads que chegaram a uma etapa posterior ao
        primeiro contato: contatado, respondeu, reunião, convertido ou perdido.
        ``conversion`` considera leads atualmente marcados como convertido.
        Ambas as taxas usam o total histórico como denominador.
        """
        period = self._validate_days(days)
        parsed_campaign_id = (
            self._validate_campaign_id(campaign_id)
            if campaign_id is not None
            else None
        )
        start_date, end_date = self._date_range(period)
        campaign_sql, campaign_params = self._campaign_filter(parsed_campaign_id)

        with self._connect() as connection:
            self._ensure_campaign_exists(connection, parsed_campaign_id)

            historical = connection.execute(
                """SELECT
                       COUNT(*) AS total,
                       SUM(CASE WHEN COALESCE(instagram_handle, '') <> ''
                                  OR COALESCE(instagram_url, '') <> ''
                                THEN 1 ELSE 0 END) AS with_instagram,
                       SUM(CASE WHEN COALESCE(phone_e164, '') <> ''
                                THEN 1 ELSE 0 END) AS with_phone
                   FROM leads
                   WHERE 1 = 1""" + campaign_sql,
                campaign_params,
            ).fetchone()

            status_rows = connection.execute(
                """SELECT status, COUNT(*) AS amount
                   FROM leads
                   WHERE 1 = 1""" + campaign_sql + " GROUP BY status",
                campaign_params,
            ).fetchall()

            period_rows = connection.execute(
                """SELECT
                       COUNT(*) AS total,
                       SUM(CASE WHEN COALESCE(instagram_handle, '') <> ''
                                  OR COALESCE(instagram_url, '') <> ''
                                THEN 1 ELSE 0 END) AS with_instagram,
                       SUM(CASE WHEN COALESCE(phone_e164, '') <> ''
                                THEN 1 ELSE 0 END) AS with_phone
                   FROM leads
                   WHERE substr(created_at, 1, 10) BETWEEN ? AND ?"""
                + campaign_sql,
                [start_date, end_date, *campaign_params],
            ).fetchone()

            trend_rows = connection.execute(
                """SELECT substr(created_at, 1, 10) AS day, COUNT(*) AS amount
                   FROM leads
                   WHERE substr(created_at, 1, 10) BETWEEN ? AND ?"""
                + campaign_sql
                + " GROUP BY substr(created_at, 1, 10) ORDER BY day ASC",
                [start_date, end_date, *campaign_params],
            ).fetchall()

        total = int(historical["total"] or 0)
        instagram_count = int(historical["with_instagram"] or 0)
        phone_count = int(historical["with_phone"] or 0)
        status_counts = self._status_counts(status_rows)
        contacted = sum(status_counts.get(status, 0) for status in _CONTACTED_STATUSES)
        converted = status_counts.get("convertido", 0)

        period_total = int(period_rows["total"] or 0)
        period_instagram = int(period_rows["with_instagram"] or 0)
        period_phone = int(period_rows["with_phone"] or 0)
        trend_by_date = {
            str(row["day"]): int(row["amount"] or 0) for row in trend_rows
        }
        daily_leads = [
            {"date": day, "count": trend_by_date.get(day, 0)}
            for day in self._date_series(start_date, end_date)
        ]

        scraping = self.get_scraping_performance(
            days=period, campaign_id=parsed_campaign_id
        )

        return {
            "period": {
                "days": period,
                "date_from": start_date,
                "date_to": end_date,
            },
            "totals": {
                "leads": total,
                "with_instagram": instagram_count,
                "without_instagram": total - instagram_count,
                "with_phone": phone_count,
                "contacted": contacted,
                "converted": converted,
            },
            "period_totals": {
                "leads": period_total,
                "with_instagram": period_instagram,
                "without_instagram": period_total - period_instagram,
                "with_phone": period_phone,
            },
            "rates": {
                "instagram_identification": self._percentage(
                    instagram_count, total
                ),
                "phone_identification": self._percentage(phone_count, total),
                "contact": self._percentage(contacted, total),
                "conversion": self._percentage(converted, total),
            },
            "by_status": status_counts,
            "daily_leads": daily_leads,
            "scraping": {
                "jobs": scraping["jobs"],
                "processed": scraping["processed"],
                "inserted": scraping["inserted"],
                "errors": scraping["errors"],
            },
        }

    def get_campaign_performance(
        self,
        *,
        include_archived: bool = True,
        campaign_id: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        """Compara campanhas por volume, funil e qualidade dos dados.

        A comparação considera todo o histórico de cada campanha. Ao informar
        ``campaign_id``, a lista fica limitada à campanha selecionada.
        """
        if not isinstance(include_archived, bool):
            raise ValidationError("include_archived deve ser verdadeiro ou falso.")

        parsed_campaign_id = (
            self._validate_campaign_id(campaign_id)
            if campaign_id is not None
            else None
        )

        clauses: list[str] = []
        params: list[Any] = []
        if not include_archived:
            clauses.append("c.status = 'active'")
        if parsed_campaign_id is not None:
            clauses.append("c.id = ?")
            params.append(parsed_campaign_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        with self._connect() as connection:
            self._ensure_campaign_exists(connection, parsed_campaign_id)
            rows = connection.execute(
                """SELECT
                       c.id,
                       c.name,
                       c.niche,
                       c.location,
                       c.status,
                       c.created_at,
                       COUNT(l.id) AS total_leads,
                       SUM(CASE WHEN l.status = 'novo' THEN 1 ELSE 0 END) AS new_leads,
                       SUM(CASE WHEN l.status = 'qualificado' THEN 1 ELSE 0 END) AS qualified,
                       SUM(CASE WHEN l.status IN (
                           'contatado', 'respondeu', 'reuniao_agendada',
                           'convertido', 'perdido'
                       ) THEN 1 ELSE 0 END) AS contacted,
                       SUM(CASE WHEN l.status = 'respondeu' THEN 1 ELSE 0 END) AS replied,
                       SUM(CASE WHEN l.status = 'reuniao_agendada' THEN 1 ELSE 0 END)
                           AS meetings,
                       SUM(CASE WHEN l.status = 'convertido' THEN 1 ELSE 0 END)
                           AS converted,
                       SUM(CASE WHEN l.status = 'perdido' THEN 1 ELSE 0 END)
                           AS lost,
                       SUM(CASE WHEN COALESCE(l.instagram_handle, '') <> ''
                                  OR COALESCE(l.instagram_url, '') <> ''
                                THEN 1 ELSE 0 END) AS with_instagram,
                       SUM(CASE WHEN COALESCE(l.phone_e164, '') <> ''
                                THEN 1 ELSE 0 END) AS with_phone
                   FROM campaigns c
                   LEFT JOIN leads l ON l.campaign_id = c.id
                   """ + where + " GROUP BY c.id ORDER BY total_leads DESC, c.id DESC",
                params,
            ).fetchall()

        results: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            total = int(item.get("total_leads") or 0)
            for key in (
                "new_leads",
                "qualified",
                "contacted",
                "replied",
                "meetings",
                "converted",
                "lost",
                "with_instagram",
                "with_phone",
            ):
                item[key] = int(item.get(key) or 0)
            item["total_leads"] = total
            item["conversion_rate"] = self._percentage(
                item["converted"], total
            )
            item["instagram_rate"] = self._percentage(
                item["with_instagram"], total
            )
            item["phone_rate"] = self._percentage(item["with_phone"], total)
            results.append(item)
        return results

    def get_scraping_performance(
        self,
        *,
        days: int = 30,
        campaign_id: Optional[int] = None,
    ) -> dict[str, Any]:
        """Resume a produtividade dos jobs de coleta no período selecionado."""
        period = self._validate_days(days)
        parsed_campaign_id = (
            self._validate_campaign_id(campaign_id)
            if campaign_id is not None
            else None
        )
        start_date, end_date = self._date_range(period)
        campaign_sql, campaign_params = self._campaign_filter(parsed_campaign_id)

        with self._connect() as connection:
            self._ensure_campaign_exists(connection, parsed_campaign_id)
            totals = connection.execute(
                """SELECT
                       COUNT(*) AS jobs,
                       SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END)
                           AS completed,
                       SUM(CASE WHEN status = 'partial' THEN 1 ELSE 0 END) AS partial,
                       SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed,
                       SUM(CASE WHEN status = 'cancelled' THEN 1 ELSE 0 END)
                           AS cancelled,
                       SUM(CASE WHEN status IN (
                           'pending', 'running', 'cancel_requested'
                       ) THEN 1 ELSE 0 END) AS active,
                       COALESCE(SUM(processed_count), 0) AS processed,
                       COALESCE(SUM(inserted_count), 0) AS inserted,
                       COALESCE(SUM(duplicate_count), 0) AS duplicates,
                       COALESCE(SUM(updated_count), 0) AS updated,
                       COALESCE(SUM(with_instagram_count), 0) AS with_instagram,
                       COALESCE(SUM(without_instagram_count), 0) AS without_instagram,
                       COALESCE(SUM(with_phone_count), 0) AS with_phone,
                       COALESCE(SUM(error_count), 0) AS errors
                   FROM scraping_jobs
                   WHERE substr(created_at, 1, 10) BETWEEN ? AND ?"""
                + campaign_sql,
                [start_date, end_date, *campaign_params],
            ).fetchone()

            daily_rows = connection.execute(
                """SELECT
                       substr(created_at, 1, 10) AS day,
                       COUNT(*) AS jobs,
                       COALESCE(SUM(processed_count), 0) AS processed,
                       COALESCE(SUM(inserted_count), 0) AS inserted,
                       COALESCE(SUM(error_count), 0) AS errors
                   FROM scraping_jobs
                   WHERE substr(created_at, 1, 10) BETWEEN ? AND ?"""
                + campaign_sql
                + " GROUP BY substr(created_at, 1, 10) ORDER BY day ASC",
                [start_date, end_date, *campaign_params],
            ).fetchall()

        result = {
            key: int(totals[key] or 0)
            for key in (
                "jobs",
                "completed",
                "partial",
                "failed",
                "cancelled",
                "active",
                "processed",
                "inserted",
                "duplicates",
                "updated",
                "with_instagram",
                "without_instagram",
                "with_phone",
                "errors",
            )
        }
        terminal_jobs = sum(
            result[key] for key in _TERMINAL_JOB_STATUSES
        )
        result["terminal_jobs"] = terminal_jobs
        result["success_rate"] = self._percentage(
            result["completed"] + result["partial"], terminal_jobs
        )
        result["instagram_rate"] = self._percentage(
            result["with_instagram"], result["processed"]
        )
        result["phone_rate"] = self._percentage(
            result["with_phone"], result["processed"]
        )
        result["insertion_rate"] = self._percentage(
            result["inserted"], result["processed"]
        )
        result["period"] = {
            "days": period,
            "date_from": start_date,
            "date_to": end_date,
        }

        daily_by_date = {
            str(row["day"]): {
                "jobs": int(row["jobs"] or 0),
                "processed": int(row["processed"] or 0),
                "inserted": int(row["inserted"] or 0),
                "errors": int(row["errors"] or 0),
            }
            for row in daily_rows
        }
        result["daily_jobs"] = [
            {"date": day, **daily_by_date.get(
                day,
                {"jobs": 0, "processed": 0, "inserted": 0, "errors": 0},
            )}
            for day in self._date_series(start_date, end_date)
        ]
        return result

    def get_recent_activities(
        self,
        *,
        limit: int = 20,
        campaign_id: Optional[int] = None,
        days: int = 30,
    ) -> list[dict[str, Any]]:
        """Lista interações mais recentes, com identificação do lead e campanha."""
        parsed_limit = self._validate_activity_limit(limit)
        period = self._validate_days(days)
        parsed_campaign_id = (
            self._validate_campaign_id(campaign_id)
            if campaign_id is not None
            else None
        )
        start_date, end_date = self._date_range(period)

        clauses = ["substr(i.created_at, 1, 10) BETWEEN ? AND ?"]
        params: list[Any] = [start_date, end_date]
        if parsed_campaign_id is not None:
            clauses.append("l.campaign_id = ?")
            params.append(parsed_campaign_id)
        where = "WHERE " + " AND ".join(clauses)
        params.append(parsed_limit)

        with self._connect() as connection:
            self._ensure_campaign_exists(connection, parsed_campaign_id)
            rows = connection.execute(
                """SELECT
                       i.id,
                       i.lead_id,
                       i.type,
                       i.content,
                       i.metadata_json,
                       i.created_at,
                       l.name AS lead_name,
                       l.campaign_id,
                       c.name AS campaign_name
                   FROM interactions i
                   JOIN leads l ON l.id = i.lead_id
                   JOIN campaigns c ON c.id = l.campaign_id
                   """ + where + " ORDER BY i.created_at DESC, i.id DESC LIMIT ?",
                params,
            ).fetchall()

        activities: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            try:
                metadata = json.loads(item.get("metadata_json") or "{}")
            except (TypeError, ValueError):
                metadata = {}
            if not isinstance(metadata, dict):
                metadata = {"value": metadata}
            item["metadata"] = metadata
            activities.append(item)
        return activities

    def get_dashboard_data(
        self,
        *,
        days: int = 30,
        campaign_id: Optional[int] = None,
        activity_limit: int = 10,
        include_archived: bool = True,
    ) -> dict[str, Any]:
        """Monta um payload único para a tela principal do dashboard."""
        period = self._validate_days(days)
        parsed_campaign_id = (
            self._validate_campaign_id(campaign_id)
            if campaign_id is not None
            else None
        )
        parsed_activity_limit = self._validate_activity_limit(activity_limit)
        if not isinstance(include_archived, bool):
            raise ValidationError("include_archived deve ser verdadeiro ou falso.")
        start_date, end_date = self._date_range(period)

        return {
            "filters": {
                "days": period,
                "campaign_id": parsed_campaign_id,
                "date_from": start_date,
                "date_to": end_date,
                "include_archived": include_archived,
            },
            "overview": self.get_overview(
                days=period,
                campaign_id=parsed_campaign_id,
            ),
            "campaigns": self.get_campaign_performance(
                include_archived=include_archived,
                campaign_id=parsed_campaign_id,
            ),
            "scraping": self.get_scraping_performance(
                days=period,
                campaign_id=parsed_campaign_id,
            ),
            "recent_activities": self.get_recent_activities(
                limit=parsed_activity_limit,
                campaign_id=parsed_campaign_id,
                days=period,
            ),
        }


__all__ = ["DashboardService"]

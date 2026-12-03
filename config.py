"""Configurações centrais do ProspectorLocal.

Este módulo centraliza caminhos, variáveis de ambiente e logging. Ele mantém
DB_PATH como alias da base legada durante a transição; a camada de banco v2
utilizará V2_DB_PATH e preservará a base antiga para migração/rollback.
"""

from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path

from dotenv import load_dotenv


# ---------------------------------------------------------------------------
# Diretórios e carregamento de ambiente
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent

# O caminho explícito evita depender do diretório de onde `python app.py` roda.
# override=False preserva variáveis de ambiente já definidas pelo sistema.
load_dotenv(dotenv_path=BASE_DIR / ".env", override=False)

DATA_DIR = BASE_DIR / "data"
INSTANCE_DIR = BASE_DIR / "instance"
LOG_DIR = BASE_DIR / "logs"
BACKUP_DIR = DATA_DIR / "backups"
EXPORT_DIR = DATA_DIR / "exports"

for directory in (DATA_DIR, INSTANCE_DIR, LOG_DIR, BACKUP_DIR, EXPORT_DIR):
    directory.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# Banco de dados
# ---------------------------------------------------------------------------
# Banco usado pela versão enviada. Mantido como alias temporário para que os
# módulos antigos continuem importando até a substituição de src/database.py.
LEGACY_DB_PATH = DATA_DIR / "prospector.db"
DB_PATH = LEGACY_DB_PATH

# Destino da nova estrutura. A migração deverá copiar/transformar a base legada
# para este arquivo somente após criar e validar um backup.
V2_DB_PATH = INSTANCE_DIR / "prospector.db"


# ---------------------------------------------------------------------------
# Configurações da aplicação
# ---------------------------------------------------------------------------
def _env_int(name: str, default: int, minimum: int = 1) -> int:
    """Lê uma variável inteira e falha claramente diante de valor inválido."""
    raw_value = os.getenv(name)
    if raw_value is None or not raw_value.strip():
        return default

    try:
        value = int(raw_value)
    except ValueError as exc:
        raise RuntimeError(
            f"A variável de ambiente {name} precisa ser um número inteiro."
        ) from exc

    if value < minimum:
        raise RuntimeError(
            f"A variável de ambiente {name} precisa ser maior ou igual a {minimum}."
        )

    return value


def _env_float(name: str, default: float, minimum: float = 0.1) -> float:
    """Lê uma variável numérica e valida seu limite mínimo."""
    raw_value = os.getenv(name)
    if raw_value is None or not raw_value.strip():
        return default

    try:
        value = float(raw_value)
    except ValueError as exc:
        raise RuntimeError(
            f"A variável de ambiente {name} precisa ser numérica."
        ) from exc

    if value < minimum:
        raise RuntimeError(
            f"A variável de ambiente {name} precisa ser maior ou igual a {minimum}."
        )

    return value


def _env_bool(name: str, default: bool = False) -> bool:
    """Interpreta valores booleanos comuns em arquivos .env."""
"""Funções centrais de normalização e validação do ProspectorLocal.

Este módulo não acessa banco de dados, navegador ou serviços externos. Ele
transforma dados brutos em representações consistentes para persistência,
deduplicação e construção de links de contato.

A biblioteca `phonenumbers` é utilizada quando instalada. Na ausência dela,
o módulo aplica validações conservadoras para números brasileiros e validação
sintática para números internacionais explícitos. O fallback não tenta inferir
DDD ausente nem completar telefones incompletos.
"""

from __future__ import annotations

import ipaddress
import re
import unicodedata
from typing import Any, Optional, Tuple
from urllib.parse import urlsplit, urlunsplit

try:  # Dependência recomendada; o fallback mantém o app utilizável.
    import phonenumbers  # type: ignore
except ImportError:  # pragma: no cover - varia conforme ambiente
    phonenumbers = None


DEFAULT_PHONE_REGION = "BR"
DEFAULT_COUNTRY_CODE = "55"

INSTAGRAM_HOSTS = {
    "instagram.com",
    "www.instagram.com",
    "m.instagram.com",
}

INSTAGRAM_RESERVED_PATHS = {
    "about",
    "accounts",
    "api",
    "challenge",
    "developer",
    "direct",
    "explore",
    "graphql",
    "legal",
    "p",
    "press",
    "reel",
    "reels",
    "stories",
    "tv",
    "web",
}

BRAZIL_DDDS = {
    "11", "12", "13", "14", "15", "16", "17", "18", "19",
    "21", "22", "24", "27", "28",
    "31", "32", "33", "34", "35", "37", "38",
    "41", "42", "43", "44", "45", "46", "47", "48", "49",
    "51", "53", "54", "55",
    "61", "62", "63", "64", "65", "66", "67", "68", "69",
    "71", "73", "74", "75", "77", "79",
    "81", "82", "83", "84", "85", "86", "87", "88", "89",
    "91", "92", "93", "94", "95", "96", "97", "98", "99",
}


class NormalizationError(ValueError):
    """Indica que um valor não pode ser normalizado com segurança."""


def clean_text(value: Any, *, max_length: Optional[int] = None) -> Optional[str]:
    """Remove caracteres de controle e espaços redundantes.

    Preserva acentos e capitalização para exibição. Retorna None para valores
    vazios ou compostos exclusivamente por espaços/caracteres de controle.
    """
    if value is None or isinstance(value, bool):
        return None

    text = unicodedata.normalize("NFKC", str(value))
    text = "".join(
        char for char in text
        if unicodedata.category(char) not in {"Cc", "Cf", "Cs"}
        or char in "\t\n\r"
    )
    text = re.sub(r"\s+", " ", text).strip()

    if not text:
        return None

    if max_length is not None:
        if max_length < 1:
            raise ValueError("max_length precisa ser maior que zero.")
        text = text[:max_length].rstrip()

    return text or None


def _digits_only(value: Any) -> str:
    """Extrai dígitos decimais, inclusive dígitos Unicode."""
    if value is None:
        return ""

    result = []
    for char in str(value):
        try:
            result.append(str(unicodedata.decimal(char)))
        except (TypeError, ValueError):
            continue
    return "".join(result)


def normalize_phone(
    raw_phone: Any,
    default_country_code: str = DEFAULT_COUNTRY_CODE,
    *,
    default_region: Optional[str] = None,
) -> Optional[str]:
    """Normaliza um telefone para E.164 ou retorna None.

    Exemplos brasileiros:
        (61) 99999-9999 -> +5561999999999
        +55 61 3333-4444 -> +556133334444

    Não completa DDD ausente. Para números locais de outros países, recomenda-
    se instalar `phonenumbers`, pois o fallback intencionalmente não adivinha
    códigos regionais.
    """
    if raw_phone is None or isinstance(raw_phone, bool):
        return None

    raw = clean_text(raw_phone)
    if not raw:
        return None

    # Extensões não fazem parte do número E.164 principal.
    raw = re.sub(
        r"\s*(?:ramal|ext\.?|extension|x|#)\s*\d{1,8}\s*$",
        "",
        raw,
        flags=re.IGNORECASE,
    ).strip()

    region = (default_region or ("BR" if default_country_code == "55" else None))
    explicit_international = raw.startswith("+") or raw.lstrip().startswith("00")

    # Normalização rigorosa pela biblioteca, quando disponível.
    if phonenumbers is not None:
        parse_value = raw
        if parse_value.startswith("00"):
            parse_value = "+" + parse_value[2:]

        try:
            parsed = phonenumbers.parse(parse_value, None if explicit_international else region)
            if not phonenumbers.is_valid_number(parsed):
                return None
            return phonenumbers.format_number(
                parsed,
                phonenumbers.PhoneNumberFormat.E164,
            )
        except (phonenumbers.NumberParseException, TypeError, ValueError):
            return None

    digits = _digits_only(raw)
    if not digits:
        return None

    used_international_dial_prefix = digits.startswith("00")
    if used_international_dial_prefix:
        digits = digits[2:]
        explicit_international = True

    # Números brasileiros que já possuem DDI.
    if digits.startswith(DEFAULT_COUNTRY_CODE) and len(digits) in {12, 13}:
        national = digits[2:]
        if _valid_brazilian_national_number(national):
            return "+" + digits
        return None

    # Formatos brasileiros com prefixo de discagem nacional.
    if default_country_code == DEFAULT_COUNTRY_CODE and not explicit_international:
        # 0 + DDD + assinante.
        if len(digits) in {11, 12} and digits.startswith("0"):
            digits = digits[1:]

        # 0 + código de operadora (2 dígitos) + DDD + assinante.
        elif len(digits) in {13, 14} and digits.startswith("0"):
            digits = digits[3:]

        if len(digits) in {10, 11} and _valid_brazilian_national_number(digits):
            return "+55" + digits

    # Sem a biblioteca, não inferir o país de destino a partir do prefixo 00.
    # Para ligações brasileiras, aceitar nesse formato somente o DDI 55 acima.
    # Números estrangeiros devem ser informados com + e, idealmente, validados
    # pela biblioteca phonenumbers.
    if used_international_dial_prefix:
        return None

    # Fallback internacional: só aceita número explicitamente internacional.
    # Sem biblioteca não é possível validar a atribuição de cada faixa nacional.
    if explicit_international and 8 <= len(digits) <= 15 and digits[0] != "0":
        return "+" + digits

    return None


def _valid_brazilian_national_number(national_number: str) -> bool:
    """Valida DDD e comprimento/estrutura básica do número brasileiro."""
    if len(national_number) not in {10, 11}:
        return False

    ddd = national_number[:2]
    subscriber = national_number[2:]

    if ddd not in BRAZIL_DDDS:
        return False

    # Celular brasileiro tem nove dígitos e começa por 9.
    if len(subscriber) == 9:
        return subscriber[0] == "9"

    # Linhas fixas possuem oito dígitos e começam pelas faixas 2 a 5.
    return subscriber[0] in {"2", "3", "4", "5"}


def whatsapp_digits(phone_e164: Any) -> Optional[str]:
    """Converte E.164 em dígitos para uso no caminho de wa.me.

    A entrada precisa ter um sinal + inicial e de 8 a 15 dígitos. A função não
    corrige nem completa números que não estejam previamente normalizados.
    """
    if not isinstance(phone_e164, str):
        return None

    value = phone_e164.strip()
    if not value.startswith("+"):
        return None

    digits = _digits_only(value[1:])
    if not 8 <= len(digits) <= 15 or digits.startswith("0"):
        return None

    return digits


def _valid_instagram_handle(handle: str) -> bool:
    if not re.fullmatch(r"[a-z0-9._]{1,30}", handle):
        return False
    if handle.startswith(".") or handle.endswith(".") or ".." in handle:
        return False
    if handle in INSTAGRAM_RESERVED_PATHS:
        return False
    return True


def normalize_instagram(value: Any) -> Tuple[Optional[str], Optional[str]]:
    """Retorna (URL canônica, handle) de um perfil Instagram identificável.

    Aceita URL de perfil, @handle ou handle puro. URLs de posts, reels,
    stories e páginas reservadas não são interpretadas como perfis.
    """
    raw = clean_text(value)
    if not raw:
        return None, None

    candidate = raw
    looks_like_url = bool(
        re.match(r"^(?:https?://)?(?:www\.|m\.)?instagram\.com(?:/|$)",
                 candidate, flags=re.IGNORECASE)
    )

    if looks_like_url:
        parse_value = candidate if "://" in candidate else "https://" + candidate
        try:
            parsed = urlsplit(parse_value)
        except ValueError:
            return None, None

        host = (parsed.hostname or "").lower()
        if host not in INSTAGRAM_HOSTS:
            return None, None

        path_parts = [part for part in parsed.path.split("/") if part]
        if len(path_parts) != 1:
            return None, None
        candidate = path_parts[0]
    else:
        # Não aceitar URLs de outros domínios ou textos com links misturados.
        if "://" in candidate or "/" in candidate or " " in candidate:
            return None, None
        candidate = candidate.lstrip("@").strip()

    handle = candidate.casefold()
    if not _valid_instagram_handle(handle):
        return None, None

    return f"https://www.instagram.com/{handle}/", handle


def extract_instagram_handle(value: Any, *, with_at: bool = False) -> Optional[str]:
    """Extrai somente o handle do Instagram; `with_at=True` inclui @."""
    _, handle = normalize_instagram(value)
    if not handle:
        return None
    return f"@{handle}" if with_at else handle


def normalize_name(value: Any, *, max_length: int = 200) -> Optional[str]:
    """Normaliza nome de estabelecimento para exibição e persistência."""
    return clean_text(value, max_length=max_length)


def normalize_address(value: Any, *, max_length: int = 500) -> Optional[str]:
    """Normaliza endereço sem remover informações relevantes de exibição."""
    return clean_text(value, max_length=max_length)


def comparison_key(value: Any) -> str:
    """Gera chave textual sem acentos e pontuação para comparação.

    A chave é apropriada para comparar nomes e endereços, mas não deve
    substituir o valor original apresentado ao usuário.
    """
    text = clean_text(value)
    if not text:
        return ""

    decomposed = unicodedata.normalize("NFKD", text)
    without_marks = "".join(
        char for char in decomposed
        if not unicodedata.combining(char)
    )
    folded = without_marks.casefold()
    return re.sub(r"[^a-z0-9]+", " ", folded).strip()


def normalize_website(value: Any) -> Optional[str]:
    """Normaliza URL HTTP(S), rejeitando esquemas perigosos ou hosts ausentes."""
    raw = clean_text(value)
    if not raw:
        return None

    # Evita esquemas executáveis; URLs sem esquema são tratadas como HTTPS.
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", raw) and not re.match(
        r"^https?://", raw, flags=re.IGNORECASE
    ):
        return None

    parse_value = raw if re.match(r"^https?://", raw, re.IGNORECASE) else "https://" + raw

    try:
        parsed = urlsplit(parse_value)
        host = parsed.hostname
        if parsed.scheme.lower() not in {"http", "https"} or not host:
            return None
        if parsed.username or parsed.password:
            return None

        host_ascii = host.encode("idna").decode("ascii").lower()
        # Host deve ser nome DNS ou IP; não aceitar espaços/controles.
        try:
            ipaddress.ip_address(host_ascii)
        except ValueError:
            if "." not in host_ascii or any(
                not label or len(label) > 63 or label.startswith("-") or label.endswith("-")
                for label in host_ascii.split(".")
            ):
                return None

        port = parsed.port
        netloc = host_ascii
        if port is not None and not (
            (parsed.scheme.lower() == "https" and port == 443)
            or (parsed.scheme.lower() == "http" and port == 80)
        ):
            netloc = f"{host_ascii}:{port}"

        path = parsed.path or "/"
        return urlunsplit((parsed.scheme.lower(), netloc, path, parsed.query, ""))
    except (UnicodeError, ValueError):
        return None


def normalize_google_maps_url(value: Any) -> Optional[str]:
    """Valida e limpa URL conhecida do Google Maps, sem inventar destinos."""
    raw = clean_text(value)
    if not raw:
        return None

    parse_value = raw if "://" in raw else "https://" + raw
    try:
        parsed = urlsplit(parse_value)
    except ValueError:
        return None

    host = (parsed.hostname or "").lower()
    allowed = {
        "google.com",
        "www.google.com",
        "maps.google.com",
        "maps.app.goo.gl",
        "goo.gl",
    }
    if host not in allowed:
        return None

    if host in {"google.com", "www.google.com", "maps.google.com"}:
        if not parsed.path.startswith("/maps"):
            return None
    elif host == "goo.gl" and not parsed.path.startswith("/maps"):
        return None

    return urlunsplit(("https", parsed.netloc, parsed.path, parsed.query, ""))


def make_dedupe_key(
    *,
    google_place_id: Any = None,
    phone_e164: Any = None,
    instagram_handle: Any = None,
    name: Any = None,
    address: Any = None,
) -> str:
    """Monta chave determinística de deduplicação por prioridade de evidência.

    A unicidade por campanha deve ser aplicada pelo repositório/banco. Esta
    função retorna apenas a chave do estabelecimento, sem incluir campaign_id.
    """
    place_id = clean_text(google_place_id)
    if place_id:
        return "place:" + place_id.casefold()

    phone = normalize_phone(phone_e164) if phone_e164 else None
    if phone:
        return "phone:" + phone

    instagram_input = instagram_handle
    if instagram_input:
        _, handle = normalize_instagram(instagram_input)
        if handle:
            return "instagram:" + handle

    normalized_name = comparison_key(name)
    normalized_address = comparison_key(address)
    return f"fallback:{normalized_name}|{normalized_address}"


__all__ = [
    "NormalizationError",
    "clean_text",
    "comparison_key",
    "extract_instagram_handle",
    "make_dedupe_key",
    "normalize_address",
    "normalize_google_maps_url",
    "normalize_instagram",
    "normalize_name",
    "normalize_phone",
    "normalize_website",
    "whatsapp_digits",
]

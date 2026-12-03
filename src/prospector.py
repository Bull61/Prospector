"""Coletor de estabelecimentos públicos do Google Maps para o ProspectorLocal v2.

Interface principal consumida pelo worker:

    iter_businesses(
        niche, location, max_results,
        config={...},
        should_cancel=callable,
    ) -> Iterator[dict[str, Any]]

O coletor entrega um estabelecimento por vez, inclusive quando não possui
telefone ou Instagram. A filtragem e a deduplicação são responsabilidades de
ScrapingService/DeduplicationService, não deste módulo.

Limites e cuidados:
- `max_results` representa o máximo de estabelecimentos processados, não uma
  promessa de cobertura integral do Google Maps.
- A quantidade realmente encontrada depende dos resultados disponibilizados
  pela fonte e da interface apresentada naquele momento.
- CAPTCHA, bloqueios ou páginas de verificação interrompem a coleta. O módulo
  não tenta contorná-los.
- A identificação de Instagram utiliza links publicamente expostos no perfil
  do Maps e, quando possível, no site oficial do estabelecimento.
- Não acessa contas privadas nem realiza login em serviços de terceiros.
"""

from __future__ import annotations

import ipaddress
import logging
import math
import re
import socket
import time
from collections.abc import Callable, Iterator, Mapping
from typing import Any, Optional
from urllib.parse import urljoin, urlsplit

try:
    from playwright.sync_api import (
        Error as PlaywrightError,
        TimeoutError as PlaywrightTimeoutError,
        sync_playwright,
    )
except ImportError:  # Permite importar o módulo mesmo antes de instalar Playwright.
    PlaywrightError = Exception  # type: ignore[assignment,misc]
    PlaywrightTimeoutError = TimeoutError  # type: ignore[assignment,misc]
    sync_playwright = None  # type: ignore[assignment]

try:
    from config import (
        MAX_SCRAPING_RESULTS,
        SCRAPER_PAGE_TIMEOUT_MS,
        logger,
    )
except ImportError:  # Compatibilidade quando src/ estiver diretamente no PYTHONPATH.
    MAX_SCRAPING_RESULTS = 100
    SCRAPER_PAGE_TIMEOUT_MS = 30_000
    logger = logging.getLogger("ProspectorLocal.scraper")

try:
    from src.validators.normalization import (
        clean_text,
        normalize_google_maps_url,
        normalize_instagram,
        normalize_website,
    )
except ImportError:  # Compatibilidade com execução tendo src/ no sys.path.
    from validators.normalization import (  # type: ignore
        clean_text,
        normalize_google_maps_url,
        normalize_instagram,
        normalize_website,
    )


GOOGLE_MAPS_URL = "https://www.google.com/maps"
DEFAULT_PAGE_TIMEOUT_MS = int(SCRAPER_PAGE_TIMEOUT_MS)
DEFAULT_ELEMENT_TIMEOUT_MS = 8_000
DEFAULT_SCROLL_PAUSE_MS = 850
MAX_SCROLL_ROUNDS = 60
MAX_WEBSITE_TIMEOUT_MS = 8_000

# Não são tentativas de evasão: apenas indicam que a fonte não disponibilizou
# a listagem normal. Nesse cenário a coleta deve parar e deixar registro no job.
_BLOCK_MARKERS = (
    "unusual traffic",
    "our systems have detected unusual traffic",
    "nossas redes detectaram tráfego incomum",
    "tráfego incomum da sua rede de computadores",
    "verify you are human",
    "confirm you are not a robot",
    "confirme que você não é um robô",
    "detected unusual traffic",
)

_IGNORED_WEBSITE_HOSTS = {
    "facebook.com",
    "www.facebook.com",
    "instagram.com",
    "www.instagram.com",
    "google.com",
    "www.google.com",
    "maps.google.com",
    "youtube.com",
    "www.youtube.com",
    "wa.me",
    "whatsapp.com",
    "www.whatsapp.com",
    "ifood.com.br",
    "www.ifood.com.br",
    "tripadvisor.com",
    "www.tripadvisor.com",
}


class ScraperError(RuntimeError):
    """Erro-base da coleta do Google Maps."""


class ScrapingBlockedError(ScraperError):
    """A fonte apresentou CAPTCHA, bloqueio ou verificação de acesso."""


class ScrapingConfigurationError(ScraperError):
    """Configuração inválida ou dependência ausente."""


def _is_cancelled(should_cancel: Optional[Callable[[], bool]]) -> bool:
    if should_cancel is None:
        return False
    try:
        return bool(should_cancel())
    except Exception:
        logger.exception("Falha ao consultar o cancelamento da coleta.")
        # Em caso de falha na consulta, interromper é a opção mais segura.
        return True


def _first_nonempty(*values: Any) -> Optional[str]:
    for value in values:
        text = clean_text(value)
        if text:
            return text
    return None


def _locator_value(page: Any, selectors: tuple[str, ...], attribute: Optional[str] = None) -> Optional[str]:
    """Obtém o primeiro texto/atributo disponível sem depender de um seletor único."""
    for selector in selectors:
        try:
            locator = page.locator(selector).first
            if locator.count() == 0:
                continue
            value = locator.get_attribute(attribute) if attribute else locator.inner_text(timeout=1_500)
            value = clean_text(value)
            if value:
                return value
        except Exception:
            continue
    return None


def _strip_accessible_label(value: Optional[str], labels: tuple[str, ...]) -> Optional[str]:
    """Remove prefixos como 'Endereço:' e 'Phone:' de rótulos do Maps."""
    value = clean_text(value)
    if not value:
        return None
    cleaned = value
    for label in labels:
        cleaned = re.sub(
            rf"^\s*{re.escape(label)}\s*:?\s*",
            "",
            cleaned,
            flags=re.IGNORECASE,
        )
    return clean_text(cleaned)


def _extract_place_id(url: Optional[str]) -> Optional[str]:
    """Extrai Place ID quando ele estiver explicitamente presente na URL."""
    if not url:
        return None
    patterns = (
        r"(?:[?&]query_place_id=|[?&]place_id=)(ChIJ[A-Za-z0-9_-]{10,})",
        r"!1s(ChIJ[A-Za-z0-9_-]{10,})",
    )
    for pattern in patterns:
        match = re.search(pattern, url, flags=re.IGNORECASE)
        if match:
            return match.group(1)
    return None


def _is_safe_public_website(url: Optional[str]) -> bool:
    """Valida conservadoramente um site antes de abri-lo para procurar Instagram.

    Bloqueia esquemas não HTTP(S), hosts locais, IPs privados/reservados e
    domínios que não resolvam para endereços públicos. Isso reduz o risco de o
    navegador local acessar serviços internos a partir de uma URL de terceiro.
    """
    normalized = normalize_website(url)
    if not normalized:
        return False

    try:
        parsed = urlsplit(normalized)
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return False

    if not host or host in _IGNORED_WEBSITE_HOSTS:
        return False
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal", ".test")):
        return False
    if port not in {80, 443}:
        return False

    try:
        ip = ipaddress.ip_address(host)
        return bool(ip.is_global)
    except ValueError:
        pass

    if "." not in host:
        return False

    try:
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, socket.gaierror):
        return False

    if not addresses:
        return False

    for address in addresses:
        try:
            resolved = ipaddress.ip_address(address[4][0])
        except (ValueError, IndexError, TypeError):
            return False
        if not resolved.is_global:
            return False
    return True


def _extract_instagram_href(page: Any) -> Optional[str]:
    selectors = (
        'a[href*="instagram.com/"]',
        'a[data-item-id*="instagram"]',
    )
    for selector in selectors:
        try:
            links = page.locator(selector)
            count = min(links.count(), 20)
            for index in range(count):
                href = links.nth(index).get_attribute("href")
                canonical, handle = normalize_instagram(href)
                if canonical and handle:
                    return canonical
        except Exception:
            continue
    return None


def _extract_instagram_from_website(context: Any, website_url: Optional[str]) -> Optional[str]:
    """Procura um link público de Instagram no site oficial do estabelecimento."""
    if not website_url or not _is_safe_public_website(website_url):
        return None

    website_page = None
    try:
        website_page = context.new_page()
        website_page.set_default_navigation_timeout(MAX_WEBSITE_TIMEOUT_MS)

        # Interrompe requisições para hosts locais/IPs não públicos em redirects
        # ou recursos secundários. A página só é usada para ler links públicos.
        def guard_request(route: Any) -> None:
            try:
                request_url = route.request.url
                parsed_request = urlsplit(request_url)
                request_host = (parsed_request.hostname or "").lower()
                if parsed_request.scheme not in {"http", "https"}:
                    route.abort()
                    return
                if (
                    request_host == "localhost"
                    or request_host.endswith((".localhost", ".local", ".internal"))
                ):
                    route.abort()
                    return
                try:
                    request_ip = ipaddress.ip_address(request_host)
                    if not request_ip.is_global:
                        route.abort()
                        return
                except ValueError:
                    pass
                route.continue_()
            except Exception:
                try:
                    route.abort()
                except Exception:
                    pass

        website_page.route("**/*", guard_request)
        website_page.goto(
            website_url,
            wait_until="domcontentloaded",
            timeout=MAX_WEBSITE_TIMEOUT_MS,
        )
        return _extract_instagram_href(website_page)
    except PlaywrightTimeoutError:
        logger.debug("Timeout ao consultar site oficial: %s", website_url)
        return None
    except PlaywrightError as exc:
        logger.debug("Não foi possível consultar o site %s: %s", website_url, exc)
        return None
    except Exception:
        logger.debug("Falha ao procurar Instagram no site %s.", website_url, exc_info=True)
        return None
    finally:
        if website_page is not None:
            try:
                website_page.close()
            except Exception:
                pass


def _collect_result_links(page: Any) -> list[dict[str, str]]:
    """Lê os links de estabelecimentos já carregados na lista do Google Maps."""
    selector = 'a[href*="/maps/place/"]'
    script = """(elements) => elements.map((element) => ({
        href: element.href || '',
        name: element.getAttribute('aria-label') ||
              element.getAttribute('title') ||
              (element.innerText || '').trim()
    }))"""

    try:
        raw_items = page.locator(selector).evaluate_all(script)
    except Exception:
        return []

    results: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw_items or []:
        if not isinstance(item, Mapping):
            continue
        href = clean_text(item.get("href"))
        name = clean_text(item.get("name"))
        if not href or not name:
            continue
        if "/maps/place/" not in href:
            continue
        if href in seen:
            continue
        seen.add(href)
        results.append({"url": href, "name": name[:200]})
    return results


def _scroll_results(page: Any) -> bool:
    """Rola a área de resultados; retorna False quando não há feed rolável."""
    try:
        feed = page.locator('div[role="feed"]').first
        if feed.count() > 0:
            before = feed.evaluate("element => element.scrollTop")
            feed.evaluate("element => element.scrollTop = element.scrollHeight")
            after = feed.evaluate("element => element.scrollTop")
            return after != before
    except Exception:
        pass

    try:
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        return True
    except Exception:
        return False


def _check_for_block(page: Any) -> None:
    """Interrompe a execução quando a página indica CAPTCHA ou bloqueio."""
    try:
        for selector in (
            'iframe[src*="recaptcha"]',
            'form[action*="Captcha"]',
            'input[name="captcha"]',
        ):
            if page.locator(selector).count() > 0:
                raise ScrapingBlockedError(
                    "O Google apresentou uma verificação de acesso/CAPTCHA. "
                    "A coleta foi interrompida sem tentar contorná-la."
                )

        body_text = page.locator("body").inner_text(timeout=2_000).casefold()
        if any(marker in body_text for marker in _BLOCK_MARKERS):
            raise ScrapingBlockedError(
                "A fonte indicou tráfego incomum ou uma verificação de acesso. "
                "A coleta foi interrompida."
            )
    except ScrapingBlockedError:
        raise
    except Exception:
        # Falha ao ler o corpo não deve ser confundida com bloqueio.
        return


def _extract_phone(page: Any) -> Optional[str]:
    """Extrai telefone bruto sem exigir que ele esteja presente."""
    selectors = (
        'a[href^="tel:"]',
        'button[data-item-id^="phone:"]',
        '[data-item-id^="phone:"]',
        'button[data-item-id*="phone"]',
        '[aria-label*="Telefone:"]',
        '[aria-label*="Phone:"]',
    )
    for selector in selectors:
        try:
            elements = page.locator(selector)
            count = min(elements.count(), 5)
            for index in range(count):
                element = elements.nth(index)
                href = element.get_attribute("href")
                aria = element.get_attribute("aria-label")
                title = element.get_attribute("title")
                text = None
                try:
                    text = element.inner_text(timeout=1_000)
                except Exception:
                    pass

                for candidate in (href, aria, title, text):
                    candidate = clean_text(candidate)
                    if not candidate:
                        continue
                    if candidate.lower().startswith("tel:"):
                        candidate = candidate[4:]
                    candidate = _strip_accessible_label(
                        candidate,
                        ("Telefone", "Phone", "Teléfono", "Tel"),
                    )
                    digits = re.sub(r"\D", "", candidate or "")
                    if 8 <= len(digits) <= 15:
                        return candidate
        except Exception:
            continue
    return None


def _extract_address(page: Any) -> Optional[str]:
    value = _locator_value(
        page,
        (
            'button[data-item-id="address"]',
            '[data-item-id="address"]',
            'button[aria-label^="Endereço"]',
            'button[aria-label^="Address"]',
            'button[aria-label^="Dirección"]',
        ),
        attribute="aria-label",
    )
    if not value:
        value = _locator_value(
            page,
            (
                'button[data-item-id="address"]',
                '[data-item-id="address"]',
            ),
        )
    return _strip_accessible_label(
        value,
        ("Endereço", "Address", "Dirección", "Adresse"),
    )


def _extract_website(page: Any) -> Optional[str]:
    selectors = (
        'a[data-item-id="authority"]',
        'a[data-item-id*="authority"]',
        'a[aria-label*="Website"]',
        'a[aria-label*="website"]',
        'a[aria-label*="Site"]',
        'a[aria-label*="site"]',
    )
    for selector in selectors:
        try:
            links = page.locator(selector)
            count = min(links.count(), 5)
            for index in range(count):
                href = links.nth(index).get_attribute("href")
                normalized = normalize_website(href)
                if normalized:
                    host = (urlsplit(normalized).hostname or "").lower()
                    if "instagram.com" not in host:
                        return normalized
        except Exception:
            continue
    return None


def _extract_category(page: Any) -> Optional[str]:
    return _locator_value(
        page,
        (
            'button.DkEaL',
            'div[role="main"] button[jsaction*="pane.rating.category"]',
            'button[aria-label*="Categoria"]',
        ),
    )


def _extract_business_details(
    page: Any,
    candidate: Mapping[str, str],
    *,
    niche: str,
    location: str,
) -> dict[str, Any]:
    """Extrai campos de um perfil do Maps, preservando campos ausentes como None."""
    try:
        page.locator("h1").first.wait_for(
            state="visible",
            timeout=DEFAULT_ELEMENT_TIMEOUT_MS,
        )
    except Exception:
        pass

    name = _first_nonempty(
        _locator_value(page, ('h1.DUwDvf', 'h1[role="heading"]', "h1")),
        candidate.get("name"),
    )
    address = _extract_address(page)
    phone = _extract_phone(page)
    website = _extract_website(page)
    instagram_url = _extract_instagram_href(page)

    if not instagram_url and website:
        instagram_url = None  # Enriquecido pelo crawler oficial logo abaixo.

    current_url = _first_nonempty(
        getattr(page, "url", None),
        candidate.get("url"),
    )
    maps_url = normalize_google_maps_url(current_url) or normalize_google_maps_url(
        candidate.get("url")
    )
    place_id = _extract_place_id(current_url) or _extract_place_id(candidate.get("url"))

    return {
        "name": name,
        "category": _extract_category(page) or niche,
        "address": address,
        "phone_raw": phone,
        "instagram_url": instagram_url,
        "website_url": website,
        "google_place_id": place_id,
        "google_maps_url": maps_url,
        "source": "google_maps",
        # `location` é contexto da consulta, não endereço do estabelecimento.
        "search_location": location,
    }


def _validate_max_results(value: Any) -> int:
    if isinstance(value, bool):
        raise ScrapingConfigurationError("max_results deve ser um inteiro positivo.")
    try:
        limit = int(value)
    except (TypeError, ValueError) as exc:
        raise ScrapingConfigurationError(
            "max_results deve ser um inteiro positivo."
        ) from exc
    if not 1 <= limit <= 10_000:
        raise ScrapingConfigurationError(
            "max_results deve estar entre 1 e 10.000."
        )
    return limit


def iter_businesses(
    niche: str,
    location: str,
    max_results: int,
    *,
    config: Optional[Mapping[str, Any]] = None,
    should_cancel: Optional[Callable[[], bool]] = None,
) -> Iterator[dict[str, Any]]:
    """Gera estabelecimentos extraídos do Google Maps, um por vez.

    `config` aceita as opções persistidas pelo ScrapingService. O filtro por
    Instagram e por telefone é aplicado posteriormente pelo serviço, para que
    os contadores de qualidade possam registrar também os dados ausentes.
    """
    niche_value = clean_text(niche, max_length=200)
    location_value = clean_text(location, max_length=300)
    if not niche_value:
        raise ScrapingConfigurationError("O nicho da busca é obrigatório.")
    if not location_value:
        raise ScrapingConfigurationError("A localização da busca é obrigatória.")

    limit = _validate_max_results(max_results)
    options = dict(config or {})
    if sync_playwright is None:
        raise ScrapingConfigurationError(
            "Playwright não está instalado. Execute: pip install playwright"
        )

    page_timeout = DEFAULT_PAGE_TIMEOUT_MS
    browser = None
    context = None
    search_page = None
    detail_page = None

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True,
                args=["--no-sandbox"],
            )
            context = browser.new_context(
                locale="pt-BR",
                viewport={"width": 1365, "height": 900},
                accept_downloads=False,
            )
            context.set_default_navigation_timeout(page_timeout)
            context.set_default_timeout(DEFAULT_ELEMENT_TIMEOUT_MS)

            search_page = context.new_page()
            search_page.goto(
                GOOGLE_MAPS_URL,
                wait_until="domcontentloaded",
                timeout=page_timeout,
            )
            search_page.wait_for_timeout(1_200)
            _check_for_block(search_page)

            search_input = search_page.locator("input#searchboxinput").first
            if search_input.count() == 0:
                search_input = search_page.get_by_role("combobox").first
            if search_input.count() == 0:
                raise ScraperError(
                    "Não foi possível localizar o campo de pesquisa do Google Maps."
                )

            search_query = f"{niche_value} em {location_value}"
            search_input.fill(search_query)
            search_input.press("Enter")

            try:
                search_page.locator('a[href*="/maps/place/"]').first.wait_for(
                    state="attached",
                    timeout=20_000,
                )
            except PlaywrightTimeoutError:
                _check_for_block(search_page)
                logger.info(
                    "Nenhum resultado do Google Maps apareceu para: %s",
                    search_query,
                )
                return

            search_page.wait_for_timeout(900)
            _check_for_block(search_page)

            # Descobre links progressivamente. A quantidade de scrolls varia com
            # a meta configurada; não há mais a meta fixa de 20 da v1.
            candidate_links: list[dict[str, str]] = []
            known_urls: set[str] = set()
            stable_rounds = 0
            scroll_rounds = 0
            target_rounds = min(
                MAX_SCROLL_ROUNDS,
                max(8, math.ceil(limit / 10) + 8),
            )

            while (
                len(candidate_links) < limit
                and scroll_rounds < target_rounds
                and stable_rounds < 4
                and not _is_cancelled(should_cancel)
            ):
                found = _collect_result_links(search_page)
                previous_count = len(candidate_links)
                for item in found:
                    if item["url"] in known_urls:
                        continue
                    known_urls.add(item["url"])
                    candidate_links.append(item)
                    if len(candidate_links) >= limit:
                        break

                if len(candidate_links) == previous_count:
                    stable_rounds += 1
                else:
                    stable_rounds = 0

                if len(candidate_links) >= limit:
                    break

                _scroll_results(search_page)
                search_page.wait_for_timeout(DEFAULT_SCROLL_PAUSE_MS)
                _check_for_block(search_page)
                scroll_rounds += 1

            if _is_cancelled(should_cancel):
                logger.info("Coleta cancelada durante a descoberta de resultados.")
                return

            if not candidate_links:
                logger.info("Google Maps não retornou estabelecimentos para %s.", search_query)
                return

            logger.info(
                "Google Maps disponibilizou %s candidatos; limite solicitado: %s.",
                len(candidate_links),
                limit,
            )

            detail_page = context.new_page()
            detail_page.set_default_navigation_timeout(page_timeout)

            emitted = 0
            for index, candidate in enumerate(candidate_links, start=1):
                if emitted >= limit or _is_cancelled(should_cancel):
                    break

                try:
                    detail_page.goto(
                        candidate["url"],
                        wait_until="domcontentloaded",
                        timeout=page_timeout,
                    )
                    detail_page.wait_for_timeout(450)
                    _check_for_block(detail_page)

                    business = _extract_business_details(
                        detail_page,
                        candidate,
                        niche=niche_value,
                        location=location_value,
                    )

                    # O site oficial é a única fonte complementar consultada
                    # para encontrar Instagram; não há busca de contas privadas.
                    if not business.get("instagram_url") and business.get("website_url"):
                        business["instagram_url"] = _extract_instagram_from_website(
                            context,
                            business["website_url"],
                        )

                    # Não descartar por telefone/Instagram ausentes. O serviço
                    # de negócio contabiliza esses campos e aplica os filtros.
                    if not business.get("name"):
                        business["name"] = candidate.get("name")

                    if not business.get("name"):
                        logger.warning(
                            "Resultado %s ignorado: nome do estabelecimento não identificado.",
                            index,
                        )
                        continue

                    emitted += 1
                    logger.info(
                        "Estabelecimento extraído %s/%s: %s | telefone=%s | Instagram=%s",
                        emitted,
                        limit,
                        business["name"],
                        "sim" if business.get("phone_raw") else "não",
                        "sim" if business.get("instagram_url") else "não",
                    )
                    yield business

                except ScrapingBlockedError:
                    raise
                except PlaywrightTimeoutError as exc:
                    # Se temos o nome do card, emitir um candidato mínimo evita
                    # perder silenciosamente o resultado por falha de detalhe.
                    logger.warning(
                        "Timeout ao abrir estabelecimento '%s': %s",
                        candidate.get("name", "sem nome"),
                        exc,
                    )
                    fallback = {
                        "name": candidate.get("name"),
                        "category": niche_value,
                        "address": None,
                        "phone_raw": None,
                        "instagram_url": None,
                        "website_url": None,
                        "google_place_id": _extract_place_id(candidate.get("url")),
                        "google_maps_url": normalize_google_maps_url(candidate.get("url")),
                        "source": "google_maps",
                        "search_location": location_value,
                    }
                    if fallback["name"]:
                        emitted += 1
                        yield fallback
                except PlaywrightError as exc:
                    logger.warning(
                        "Falha Playwright no estabelecimento '%s': %s",
                        candidate.get("name", "sem nome"),
                        exc,
                    )
                    continue
                except Exception:
                    logger.exception(
                        "Erro ao processar o estabelecimento '%s'.",
                        candidate.get("name", "sem nome"),
                    )
                    continue

    except ScrapingBlockedError:
        logger.error("Coleta interrompida por bloqueio ou verificação do Google Maps.")
        raise
    except PlaywrightTimeoutError as exc:
        raise ScraperError(
            "O Google Maps excedeu o tempo limite durante a pesquisa."
        ) from exc
    except PlaywrightError as exc:
        raise ScraperError(f"Falha de automação do navegador: {exc}") from exc
    finally:
        # O fechamento é feito também quando o generator é encerrado por
        # cancelamento, exceção ou pelo worker após alcançar max_results.
        for resource in (detail_page, search_page):
            if resource is not None:
                try:
                    resource.close()
                except Exception:
                    pass
        if context is not None:
            try:
                context.close()
            except Exception:
                pass
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass


def buscar_leads(nicho: str, local: str) -> list[dict[str, Any]]:
    """Adaptador temporário compatível com a assinatura pública da v1.

    O app antigo espera uma lista com `nome_negocio`, `telefone` e
    `instagram_handle`. O worker v2 deve utilizar `iter_businesses()` para
    manter a execução incremental e o cancelamento cooperativo.
    """
    results: list[dict[str, Any]] = []
    for business in iter_businesses(
        nicho,
        local,
        max_results=MAX_SCRAPING_RESULTS,
        config={"require_instagram": False, "include_without_phone": True},
    ):
        results.append(
            {
                **business,
                "nome_negocio": business.get("name"),
                "telefone": business.get("phone_raw"),
                "instagram_handle": (
                    normalize_instagram(business.get("instagram_url"))[1]
                    if business.get("instagram_url")
                    else None
                ),
            }
        )
    return results


def extrair_handle_ig(url: str) -> Optional[str]:
    """Compatibilidade com a função auxiliar exposta pela versão anterior."""
    canonical, handle = normalize_instagram(url)
    return f"@{handle}" if canonical and handle else None


def extract_instagram_from_website(context: Any, website_url: str) -> Optional[str]:
    """Compatibilidade com a função auxiliar exposta pela versão anterior."""
    canonical = _extract_instagram_from_website(context, website_url)
    if not canonical:
        return None
    _, handle = normalize_instagram(canonical)
    return f"@{handle}" if handle else None


__all__ = [
    "GOOGLE_MAPS_URL",
    "ScraperError",
    "ScrapingBlockedError",
    "ScrapingConfigurationError",
    "buscar_leads",
    "extrair_handle_ig",
    "extract_instagram_from_website",
    "iter_businesses",
]


if __name__ == "__main__":  # Execução manual apenas para diagnóstico local.
    logging.basicConfig(level=logging.INFO)
    for item in iter_businesses(
        "Pizzarias",
        "Brasília - DF",
        max_results=10,
    ):
        print(item)

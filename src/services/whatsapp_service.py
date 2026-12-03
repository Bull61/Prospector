"""Serviço de preparação e registro de contatos via WhatsApp.

O serviço não envia mensagens e não controla o aplicativo do usuário. Ele:
- valida o telefone de um lead e converte para dígitos E.164;
- constrói o link universal https://wa.me/;
- fornece um deep link whatsapp:// como alternativa em navegadores móveis;
- pode gerar um QR Code local para transferir o contato do computador ao celular;
- registra a solicitação de abertura sem alterar o status do lead;
- confirma o contato somente quando o usuário declara que o realizou.

O link universal é o mecanismo recomendado. Em um celular com WhatsApp
instalado, o sistema operacional/navegador pode direcionar o link ao aplicativo.
Em um computador, o navegador poderá abrir WhatsApp Web ou o cliente desktop.
Um computador não consegue abrir remotamente o WhatsApp instalado em outro
aparelho; para esse cenário, o QR Code deve ser exibido na interface e lido
com a câmera do celular.
"""

from __future__ import annotations

import base64
import io
from pathlib import Path
from typing import Any, Mapping, Optional
from urllib.parse import quote

try:
    from src.database import NotFoundError, ValidationError
    from src.services.lead_service import LeadService
    from src.repositories.interaction_repository import InteractionRepository
    from src.validators.normalization import normalize_phone, whatsapp_digits
except ImportError:  # Compatibilidade quando src/ estiver diretamente no PYTHONPATH.
    from database import NotFoundError, ValidationError  # type: ignore
    from services.lead_service import LeadService  # type: ignore
    from repositories.interaction_repository import InteractionRepository  # type: ignore
    from validators.normalization import normalize_phone, whatsapp_digits  # type: ignore


MAX_MESSAGE_LENGTH = 10_000
MAX_QR_URL_BYTES = 2_800
DEFAULT_COUNTRY_CODE = "55"


class WhatsAppServiceError(RuntimeError):
    """Erro base para operações específicas do WhatsApp."""


class WhatsAppQRCodeUnavailable(WhatsAppServiceError):
    """Indica que a dependência opcional de QR Code não está instalada."""


class WhatsAppService:
    """Constrói links de WhatsApp e registra eventos comerciais.

    Args:
        lead_service: serviço de leads opcional para injeção.
        interaction_repository: repositório de interações opcional.
        db_path: caminho SQLite utilizado pelos componentes padrão.
        default_country_code: código do país para números locais sem DDI.

    A classe não abre URLs no servidor e não envia mensagens. A camada de
    interface deve abrir ``universal_url`` ou exibir ``qr_data_uri`` após uma
    ação explícita do usuário.
    """

    def __init__(
        self,
        lead_service: Optional[LeadService] = None,
        interaction_repository: Optional[InteractionRepository] = None,
        db_path: Optional[str | Path] = None,
        default_country_code: str = DEFAULT_COUNTRY_CODE,
    ) -> None:
        if lead_service is not None and db_path is not None:
            raise ValueError("Informe lead_service ou db_path, não ambos.")

        if not isinstance(default_country_code, str):
            raise ValidationError("default_country_code deve ser textual.")
        country_code = "".join(ch for ch in default_country_code if ch.isdigit())
        if not 1 <= len(country_code) <= 3 or country_code.startswith("0"):
            raise ValidationError("Código internacional do país inválido.")

        self.default_country_code = country_code
        self.lead_service = lead_service or LeadService(db_path=db_path)

        if interaction_repository is not None:
            self.interaction_repository = interaction_repository
        elif lead_service is not None:
            # Reutiliza o mesmo repositório/banco do LeadService injetado.
            self.interaction_repository = lead_service.interaction_repository
        else:
            self.interaction_repository = InteractionRepository(db_path=db_path)

    # ------------------------------------------------------------------
    # Validação
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_id(value: Any, field: str) -> int:
        if isinstance(value, bool):
            raise ValidationError(f"{field} deve ser um identificador inteiro positivo.")
        try:
            parsed = int(value)
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                f"{field} deve ser um identificador inteiro positivo."
            ) from exc
        if parsed <= 0:
            raise ValidationError(f"{field} deve ser maior que zero.")
        return parsed

    @staticmethod
    def _validate_message(message: Any) -> str:
        if not isinstance(message, str):
            raise ValidationError("A mensagem do WhatsApp deve ser textual.")
        cleaned = message.strip()
        if not cleaned:
            raise ValidationError("A mensagem do WhatsApp não pode estar vazia.")
        if len(cleaned) > MAX_MESSAGE_LENGTH:
            raise ValidationError(
                f"A mensagem não pode exceder {MAX_MESSAGE_LENGTH} caracteres."
            )
        return cleaned

    def _get_lead_and_phone(self, lead_id: Any) -> tuple[int, dict[str, Any], str, str]:
        parsed_id = self._validate_id(lead_id, "lead_id")
        lead = self.lead_service.get(parsed_id)

        # phone_e164 é a fonte preferencial. phone_raw/phone são fallbacks para
        # registros importados ou integrações que ainda retornem nomes antigos.
        raw_phone = (
            lead.get("phone_e164")
            or lead.get("phone_raw")
            or lead.get("phone")
            or lead.get("telefone")
        )
        normalized = normalize_phone(
            raw_phone,
            default_country_code=self.default_country_code,
        )
        if not normalized:
            raise ValidationError(
                "Este lead não possui um telefone válido para WhatsApp. "
                "Revise o número e o código do país no cadastro."
            )

        digits = whatsapp_digits(normalized)
        if not digits:
            raise ValidationError(
                "Não foi possível preparar o telefone para o WhatsApp."
            )

        return parsed_id, lead, normalized, digits

    # ------------------------------------------------------------------
    # Links e QR Code
    # ------------------------------------------------------------------

    @staticmethod
    def _build_universal_url(phone_digits: str, message: str) -> str:
        encoded_message = quote(message, safe="", encoding="utf-8", errors="strict")
        return f"https://wa.me/{phone_digits}?text={encoded_message}"

    @staticmethod
    def _build_mobile_deep_link(phone_digits: str, message: str) -> str:
        encoded_message = quote(message, safe="", encoding="utf-8", errors="strict")
        return f"whatsapp://send?phone={phone_digits}&text={encoded_message}"

    @staticmethod
    def _make_qr_data_uri(url: str) -> str:
        """Gera QR localmente; não envia o telefone/mensagem a serviço externo."""
        if len(url.encode("utf-8")) > MAX_QR_URL_BYTES:
            raise ValidationError(
                "O link ficou muito extenso para gerar um QR Code confiável. "
                "Reduza a mensagem ou utilize o link para copiar."
            )

        try:
            import qrcode
            from qrcode.constants import ERROR_CORRECT_M
        except ImportError as exc:  # pragma: no cover - depende do ambiente
            raise WhatsAppQRCodeUnavailable(
                "A geração de QR Code requer a dependência 'qrcode[pil]'."
            ) from exc

        qr = qrcode.QRCode(
            version=None,
            error_correction=ERROR_CORRECT_M,
            box_size=8,
            border=4,
        )
        qr.add_data(url)
        qr.make(fit=True)
        image = qr.make_image(fill_color="black", back_color="white")

        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
        return f"data:image/png;base64,{encoded}"

    def build_contact_payload(
        self,
        lead_id: Any,
        message: Any,
        *,
        draft_id: Optional[Any] = None,
        include_qr: bool = False,
    ) -> dict[str, Any]:
        """Prepara os destinos de contato para um lead, sem registrar abertura.

        Retorna um link universal ``wa.me`` (recomendado), um deep link móvel
        opcional e, quando solicitado, um QR Code gerado localmente. O QR deve
        ser exibido na tela do computador para leitura pela câmera do celular.
        """
        cleaned_message = self._validate_message(message)
        parsed_id, lead, phone_e164, phone_digits = self._get_lead_and_phone(
            lead_id
        )

        parsed_draft_id = None
        if draft_id is not None:
            parsed_draft_id = self._validate_id(draft_id, "draft_id")

        universal_url = self._build_universal_url(phone_digits, cleaned_message)
        mobile_deep_link = self._build_mobile_deep_link(
            phone_digits, cleaned_message
        )

        payload: dict[str, Any] = {
            "lead_id": parsed_id,
            "business_name": lead.get("name") or lead.get("nome_negocio"),
            "phone_e164": phone_e164,
            "phone_digits": phone_digits,
            "draft_id": parsed_draft_id,
            "message": cleaned_message,
            "universal_url": universal_url,
            "mobile_deep_link": mobile_deep_link,
            "recommended_target": "universal_url",
            "mobile_handoff": {
                "available": True,
                "method": "qr_code",
                "instruction": (
                    "Exiba o QR Code na tela do computador e leia com a câmera "
                    "do celular para abrir a conversa no WhatsApp instalado."
                ),
            },
            "qr_data_uri": None,
        }

        if include_qr:
            payload["qr_data_uri"] = self._make_qr_data_uri(universal_url)

        return payload

    # Alias explícito para uso em rotas ou componentes existentes.
    def build_link(
        self,
        lead_id: Any,
        message: Any,
        *,
        draft_id: Optional[Any] = None,
    ) -> str:
        """Retorna somente o link universal ``wa.me``."""
        return self.build_contact_payload(
            lead_id,
            message,
            draft_id=draft_id,
            include_qr=False,
        )["universal_url"]

    def build_qr_code(
        self,
        lead_id: Any,
        message: Any,
    ) -> dict[str, Any]:
        """Retorna o payload do contato com QR Code PNG em data URI."""
        return self.build_contact_payload(
            lead_id,
            message,
            include_qr=True,
        )

    # ------------------------------------------------------------------
    # Registro de eventos comerciais
    # ------------------------------------------------------------------

    def record_open_requested(
        self,
        lead_id: Any,
        *,
        draft_id: Optional[Any] = None,
        access_method: str = "browser",
    ) -> dict[str, Any]:
        """Registra que o usuário solicitou a abertura do WhatsApp.

        Este evento não comprova que o aplicativo abriu ou que a mensagem foi
        enviada. Por isso, o status comercial do lead não é alterado.
        """
        parsed_id = self._validate_id(lead_id, "lead_id")
        self.lead_service.get(parsed_id)  # Garante que o lead existe.

        if not isinstance(access_method, str) or access_method.strip().lower() not in {
            "browser", "mobile_deep_link", "qr_code", "copy_link"
        }:
            raise ValidationError(
                "access_method deve ser browser, mobile_deep_link, qr_code ou copy_link."
            )

        metadata: dict[str, Any] = {
            "access_method": access_method.strip().lower(),
            "event_semantics": "open_requested_not_delivery_confirmation",
        }
        if draft_id is not None:
            metadata["draft_id"] = self._validate_id(draft_id, "draft_id")

        return self.interaction_repository.create(
            parsed_id,
            "whatsapp_opened",
            "O usuário solicitou a abertura do WhatsApp a partir do ProspectorLocal.",
            metadata,
        )

    def confirm_contact(
        self,
        lead_id: Any,
        *,
        note: Optional[str] = None,
        metadata: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        """Confirma contato somente após declaração explícita do usuário."""
        parsed_id = self._validate_id(lead_id, "lead_id")
        self.lead_service.get(parsed_id)

        if note is not None and not isinstance(note, str):
            raise ValidationError("note deve ser textual.")
        if metadata is not None and not isinstance(metadata, Mapping):
            raise ValidationError("metadata deve ser um objeto.")

        return self.lead_service.confirm_contact(
            parsed_id,
            content=(note.strip() if note and note.strip() else None),
            metadata=dict(metadata or {}),
        )


# Nome alternativo para facilitar importações em rotas mais antigas.
WhatsAppManager = WhatsAppService

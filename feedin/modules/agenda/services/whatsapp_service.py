import logging
import re
from typing import Optional
import requests
from flask import current_app, url_for
from feedin import database as db
from feedin.modules.empresa.models import ClienteContato

logger = logging.getLogger(__name__)


def normalizar_telefone_br(valor: Optional[str]) -> Optional[str]:
    if not valor:
        return None
    digitos = re.sub(r"\D+", "", str(valor))
    if not digitos:
        return None
    if len(digitos) in (10, 11) and not digitos.startswith("55"):
        return f"55{digitos}"
    return digitos


def _resolver_destino_whatsapp(agendamento) -> Optional[str]:
    cliente = getattr(agendamento, "cliente", None)
    cliente_id = getattr(agendamento, "cliente_id", None)

    if cliente_id:
        contato = (
            ClienteContato.query.filter_by(
                cliente_id=cliente_id,
                tipo="whatsapp",
                aceita_notificacao=True,
            )
            .order_by(ClienteContato.is_padrao.desc())
            .first()
        )
        if contato and contato.valor:
            return normalizar_telefone_br(contato.valor)

    if cliente:
        whatsapp_direto = getattr(cliente, "whatsapp", None)
        if whatsapp_direto and str(whatsapp_direto).strip():
            return normalizar_telefone_br(whatsapp_direto)

    return None


def _montar_url_comprovante(agendamento_id: int) -> str:
    try:
        return url_for(
            "agenda_bp.visualizar_comprovante",
            agendamento_id=agendamento_id,
            _external=True,
        )
    except RuntimeError:
        base_url = (current_app.config.get("APP_BASE_URL") or "").rstrip("/")
        if base_url:
            return f"{base_url}/agenda/comprovante/{agendamento_id}"
        return f"/agenda/comprovante/{agendamento_id}"


class WhatsappService:
    @staticmethod
    def enviar_texto(app, tipo: str, numero: str, mensagem: str) -> bool:
        """
        Ponto único de envio de mensagens de texto (WhatsApp/SMS) via Evolution API ou Z-API.
        """
        cfg_app = app or current_app
        api_url = cfg_app.config.get("WHATSAPP_API_URL")
        destino_norm = normalizar_telefone_br(numero)

        if not destino_norm:
            logger.warning(f"⚠️ [{tipo.upper()} OMITIDO] Destino inválido: {numero}")
            return False

        if not api_url:
            logger.warning(
                f"⚠️ [{tipo.upper()} OMITIDO] WHATSAPP_API_URL não configurada. Destino: {destino_norm}"
            )
            return False

        provider = (cfg_app.config.get("WHATSAPP_PROVIDER") or "evolution").lower().strip()

        if provider == "zapi":
            token = cfg_app.config.get("WHATSAPP_API_TOKEN") or cfg_app.config.get("WHATSAPP_API_KEY")
            headers = {"Content-Type": "application/json"}
            if token:
                headers["Client-Token"] = token
            payload = {"phone": destino_norm, "message": mensagem}
        else:
            api_key = cfg_app.config.get("WHATSAPP_API_KEY") or cfg_app.config.get("WHATSAPP_API_TOKEN")
            headers = {"Content-Type": "application/json"}
            if api_key:
                headers["apikey"] = api_key
            payload = {
                "number": destino_norm,
                "text": mensagem,
                "options": {
                    "delay": 1200,
                    "presence": "composing",
                    "linkPreview": True,
                },
            }

        try:
            response = requests.post(api_url, json=payload, headers=headers, timeout=10)
            response.raise_for_status()
            logger.info(
                f"📱 [{tipo.upper()} API] Sucesso ({provider}, HTTP {response.status_code}) para {destino_norm}"
            )
            return True
        except Exception as exc:
            logger.exception(
                f"[WhatsApp] Falha ao enviar mensagem ({provider}) para {destino_norm}: {exc}"
            )
            return False

    @staticmethod
    def enviar_comprovante_agendamento(agendamento_id: int) -> bool:
        """
        Recupera os dados do agendamento concluído, monta o link do comprovante
        e envia via WhatsappService.enviar_texto.
        """
        from feedin.modules.agenda.models import AghAgendamento

        agendamento = db.session.get(AghAgendamento, agendamento_id)
        if not agendamento or str(agendamento.status).lower() != "concluido":
            logger.warning(
                "[WhatsApp] Cancelado disparo: Agendamento %s não encontrado ou não concluído.",
                agendamento_id,
            )
            return False

        phone_clean = _resolver_destino_whatsapp(agendamento)
        if not phone_clean:
            logger.info(
                "[WhatsApp] Agendamento %s sem WhatsApp válido/habilitado para notificação.",
                agendamento_id,
            )
            return False

        cliente = getattr(agendamento, "cliente", None)
        nome_raw = (getattr(cliente, "nome", None) or "").strip()
        nome_cliente = nome_raw.split()[0] if nome_raw else "Cliente"

        empresa = getattr(agendamento, "empresa", None)
        empresa_nome = getattr(empresa, "razao_social", None) or "Nosso Estabelecimento"
        valor_total = float(getattr(agendamento, "valor_total", 0.0) or 0.0)
        url_comprovante = _montar_url_comprovante(agendamento.id)

        mensagem = (
            f"Olá, *{nome_cliente}*! 👋\n\n"
            f"Seu pagamento na *{empresa_nome}* no valor de *R$ {valor_total:.2f}* foi confirmado com sucesso!\n\n"
            f"📄 *Acesse seu comprovante de atendimento:*\n"
            f"{url_comprovante}\n\n"
            f"Agradecemos a preferência e até breve!"
        )

        return WhatsappService.enviar_texto(current_app, "whatsapp", phone_clean, mensagem)

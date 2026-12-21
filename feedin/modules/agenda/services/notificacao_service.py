import re
import uuid
import threading
import smtplib
import logging
from zoneinfo import ZoneInfo
from datetime import datetime
from typing import TYPE_CHECKING, Tuple, Optional, Any, Dict

if TYPE_CHECKING:
    from feedin.modules.agenda.models import AghAgendamento, AghNotificacao

import requests
from sqlalchemy.exc import IntegrityError
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from flask import current_app

from feedin import database as db
from feedin.modules.agenda.models import AghNotificacao, AghAgendamento
from feedin.modules.empresa.models import (
    ClienteBeneficiario,
    ClienteContato,
    EseLogMensagemAutomatica,
    EseNotificacao, ColaboradorContrato, EseColaboradorServicoHabilidade,
)

logger = logging.getLogger(__name__)

# Fuso horário padrão do sistema
TZ_BRASIL = ZoneInfo('America/Sao_Paulo')


# =========================================================================
# 🛠️ HELPERS INTERNOS DE IDENTIDADE E CONTATO
# =========================================================================

def _modelos_agenda():
    from feedin.modules.agenda.models import AghAgendamento, AghNotificacao
    return AghAgendamento, AghNotificacao

def _normalizar_destino_mensageria(canal: str, destino: Optional[str]) -> Optional[str]:
    if not destino:
        return None
    valor = str(destino).strip()
    if not valor:
        return None

    if canal in ('whatsapp', 'sms'):
        digitos = re.sub(r'\D+', '', valor)
        if not digitos:
            return None
        # Normaliza números brasileiros sem DDI (10 ou 11 dígitos) para 55 + DDD + número
        if len(digitos) in (10, 11) and not digitos.startswith('55'):
            digitos = f"55{digitos}"
        return digitos

    return valor


from typing import Any, Optional
import uuid
from feedin import database as db


def _resolver_cliente_cadastro(cliente_id_or_obj: Any) -> Optional[Any]:
    """
    Resolve o registro de `ModCadastroCliente` aceitando:
    - instância de `ModCadastroCliente`
    - UUID da PK (`id`, String(36))
    - `usuario_id` (Integer/FK legado)
    """
    if not cliente_id_or_obj:
        return None

    from feedin.modules.auth.models import ModCadastroCliente

    if isinstance(cliente_id_or_obj, ModCadastroCliente):
        return cliente_id_or_obj

    val_str = str(cliente_id_or_obj).strip()
    if not val_str:
        return None

    try:
        uuid_obj = uuid.UUID(val_str)
        cliente = db.session.get(ModCadastroCliente, str(uuid_obj))
        if cliente:
            return cliente
        return ModCadastroCliente.query.filter_by(usuario_id=str(uuid_obj)).first()
    except (ValueError, TypeError):
        pass

    if val_str.isdigit():
        return ModCadastroCliente.query.filter_by(usuario_id=int(val_str)).first()

    return None


def _resolver_cliente_uuid(cliente_id_or_obj: Any) -> Optional[str]:
    """
    Retorna a PK UUID (`mod_cadastro_cliente.id`) compatível com FKs como
    `EseLogMensagemAutomatica.cliente_id` e `AghAgendamento.cliente_id`.
    """
    cliente = _resolver_cliente_cadastro(cliente_id_or_obj)
    if cliente and getattr(cliente, 'id', None):
        return str(cliente.id).strip()

    if cliente_id_or_obj:
        val_str = str(cliente_id_or_obj).strip()
        try:
            return str(uuid.UUID(val_str))
        except (ValueError, TypeError):
            return None
    return None


def _resolver_usuario_uuid(cliente_id_or_obj: Any) -> Optional[str]:
    """
    Garante a recuperação de identificador para notificações In-App (`AghNotificacao`).
    Prioriza `usuario_id` quando existente; caso seja cliente de balcão sem vínculo Core,
    faz fallback para o UUID do cadastro (`cliente.id`).
    """
    if not cliente_id_or_obj:
        return None

    from feedin.modules.auth.models import ModCadastroCliente

    if isinstance(cliente_id_or_obj, ModCadastroCliente):
        if getattr(cliente_id_or_obj, 'usuario_id', None) is not None:
            return str(cliente_id_or_obj.usuario_id).strip()
        return str(cliente_id_or_obj.id).strip() if getattr(cliente_id_or_obj, 'id', None) else None

    val_str = str(cliente_id_or_obj).strip()
    try:
        uuid_obj = uuid.UUID(val_str)
        cliente = ModCadastroCliente.query.filter_by(id=str(uuid_obj)).first()
        if cliente and getattr(cliente, 'usuario_id', None) is not None:
            return str(cliente.usuario_id).strip()
        return str(uuid_obj)
    except (ValueError, TypeError):
        if val_str.isdigit():
            cliente = ModCadastroCliente.query.filter_by(usuario_id=int(val_str)).first()
            if cliente and getattr(cliente, 'usuario_id', None) is not None:
                return str(cliente.usuario_id).strip()

    logger.warning(f"⚠️ [IDENTIDADE] Não foi possível resolver UUID válido para a referência: {cliente_id_or_obj}")
    return val_str if val_str else None


# =========================================================================
# 📅 1. SERVIÇO DE NOTIFICAÇÕES DO MÓDULO AGENDA (AGH)
# =========================================================================
class AghNotificacaoService:

    @staticmethod
    def criar_notificacao(
            empresa_id: int,
            destinatario_id: Any,
            papel_destinatario: str,
            titulo: str,
            mensagem: str,
            tipo_evento: str,
            remetente_id: Optional[Any] = None,
            agendamento_id: Optional[int] = None,
            beneficiario_id: Optional[int] = None,
            nivel: str = "info",
            payload_extra: Optional[Dict[str, Any]] = None
    ) -> Optional[AghNotificacao]:
        """
        Registra notificações internas exclusivas do Módulo de Agenda (tabela `agh_notificacoes`).
        Garante que destinatario_id e remetente_id sejam UUIDs em formato string.
        """
        try:
            uuid_destinatario = _resolver_usuario_uuid(destinatario_id)
            uuid_remetente = _resolver_usuario_uuid(remetente_id) if remetente_id else None

            notificacao = AghNotificacao(
                id=str(uuid.uuid4()),
                empresa_id=empresa_id,
                destinatario_id=uuid_destinatario,
                papel_destinatario=papel_destinatario,
                remetente_id=uuid_remetente,
                agendamento_id=agendamento_id,
                beneficiario_id=beneficiario_id,
                titulo=titulo,
                mensagem=mensagem,
                tipo_evento=tipo_evento,
                nivel=nivel,
                payload_extra=payload_extra or {},
                lida=False,
                criado_em=datetime.now(TZ_BRASIL)
            )
            db.session.add(notificacao)
            db.session.commit()
            return notificacao
        except Exception as e:
            db.session.rollback()
            logger.error(f"[ERRO AghNotificacaoService]: Falha ao registrar notificação da Agenda - {str(e)}")
            return None

    @classmethod
    def disparar(cls, *args, **kwargs) -> Optional[AghNotificacao]:
        return cls.criar_notificacao(*args, **kwargs)

    @staticmethod
    def notificar_falta_cliente(
            agendamento_id: int,
            colaborador_usuario_id: Optional[str] = None,
            colaborador_nome: Optional[str] = None,
            motivo: str = "ausencia_cliente"
    ) -> bool:
        """
        Processa e registra o não-comparecimento do cliente na agenda.
        """
        agendamento = db.session.get(AghAgendamento, agendamento_id)
        if not agendamento:
            logger.warning(f"[AGH NOTIFICAÇÃO] Agendamento ID #{agendamento_id} não encontrado.")
            return False

        agora_local = datetime.now(TZ_BRASIL)

        agendamento.status = 'FALTA'
        if hasattr(agendamento, 'atualizado_em'):
            agendamento.atualizado_em = agora_local

        try:
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            logger.error(
                f"[AGH NOTIFICAÇÃO] Erro ao atualizar status de falta do agendamento #{agendamento_id}: {str(e)}"
            )
            return False

        # Identificação de Beneficiários (Pet, Veículo, Dependente)
        beneficiario_info = ""
        beneficiario_id = getattr(agendamento, 'beneficiario_id', None)
        if beneficiario_id:
            beneficiario = db.session.get(ClienteBeneficiario, beneficiario_id)
            if beneficiario:
                tipo_p = getattr(beneficiario, 'tipo_persona', None)
                if tipo_p == 'pet':
                    beneficiario_info = f" (Pet: {beneficiario.nome})"
                elif tipo_p == 'veiculo':
                    beneficiario_info = f" (Veículo: {beneficiario.nome})"
                else:
                    beneficiario_info = f" ({beneficiario.nome})"

        data_agendamento_fmt = (
            agendamento.data_hora_inicio.strftime("%d/%m/%Y às %H:%M")
            if getattr(agendamento, 'data_hora_inicio', None) else ""
        )
        agora_apontamento_fmt = agora_local.strftime("%d/%m/%Y às %H:%M")
        nome_operador = colaborador_nome or "Colaborador"

        # Resolução estrita do UUID do destinatário
        cliente_ref = getattr(agendamento, 'cliente', None) or agendamento.cliente_id
        uuid_cliente = _resolver_usuario_uuid(cliente_ref)

        # 1. NOTIFICAÇÃO IN-APP DA AGENDA
        mensagem_notif = (
            f"Foi registrada uma falta referente ao seu agendamento de {data_agendamento_fmt}{beneficiario_info}.\n"
            f"Apontamento realizado por: {nome_operador} em {agora_apontamento_fmt}."
        )

        remetente_resolved = _resolver_usuario_uuid(colaborador_usuario_id) or (
            str(agendamento.profissional_id) if getattr(agendamento, 'profissional_id', None) else None
        )

        AghNotificacaoService.criar_notificacao(
            empresa_id=agendamento.empresa_id,
            destinatario_id=uuid_cliente,
            papel_destinatario='cliente',
            remetente_id=remetente_resolved,
            agendamento_id=agendamento.id,
            beneficiario_id=beneficiario_id,
            titulo="⚠️ Apontamento de Ausência",
            mensagem=mensagem_notif,
            tipo_evento="falta_cliente",
            nivel="warning",
            payload_extra={
                'colaborador_nome': nome_operador,
                'data_apontamento': agora_apontamento_fmt
            }
        )

        # 2. DISPARO EXTERNO (OPCIONAL/BACKGROUND)
        contato_preferencial = ClienteContato.query.filter_by(
            cliente_id=agendamento.cliente_id,
            aceita_notificacao=True
        ).order_by(ClienteContato.is_padrao.desc()).first()

        if not contato_preferencial:
            logger.info(
                f"[AGH NOTIFICAÇÃO] Notificação in-app gerada para Cliente UUID '{uuid_cliente}'. Sem canais externos ativos."
            )
            return True

        tipo_canal = (contato_preferencial.tipo or '').lower().strip()
        destino = _normalizar_destino_mensageria(tipo_canal, contato_preferencial.valor)
        if not destino:
            logger.warning(f"[AGH NOTIFICAÇÃO] Destino inválido para canal '{tipo_canal}' no agendamento #{agendamento_id}.")
            return True

        cliente_obj = getattr(agendamento, 'cliente', None) or _resolver_cliente_cadastro(agendamento.cliente_id)
        nome_cliente = cliente_obj.nome.split()[0] if cliente_obj and getattr(cliente_obj, 'nome', None) else 'Cliente'

        assunto = "Aviso de Agendamento - Não Comparecimento"
        mensagem_txt = (
            f"Olá, {nome_cliente}!\n\n"
            f"Identificamos que você não pôde comparecer ao seu agendamento em {data_agendamento_fmt}{beneficiario_info}.\n"
            f"O apontamento foi feito por {nome_operador} em {agora_apontamento_fmt}.\n\n"
            f"Seu horário foi liberado. Para agendar um novo horário, acesse nosso aplicativo."
        )

        app_instance = current_app._get_current_object()
        thread = threading.Thread(
            target=AghNotificacaoService._disparar_canal_externo_bg,
            args=(app_instance, tipo_canal, destino, assunto, mensagem_txt)
        )
        thread.daemon = True
        thread.start()

        return True

    @staticmethod
    def _disparar_canal_externo_bg(app, tipo_canal: str, destino: str, assunto: str, mensagem: str) -> None:
        with app.app_context():
            try:
                if tipo_canal == 'email':
                    AghNotificacaoService._enviar_email_smtp(app, destino, assunto, mensagem)
                elif tipo_canal in ['whatsapp', 'sms']:
                    AghNotificacaoService._enviar_mensageria_api(app, tipo_canal, destino, mensagem)
            except Exception as e:
                logger.error(f"[ERRO DISPARO BACKGROUND AGH] Falha ao enviar por {tipo_canal} para {destino}: {str(e)}")

    @staticmethod
    def _enviar_email_smtp(app, email_destino: str, assunto: str, mensagem: str) -> bool:
        from email.header import Header
        from email.mime.multipart import MIMEMultipart
        from email.mime.text import MIMEText

        smtp_server = app.config.get('MAIL_SERVER', 'smtp.gmail.com')
        smtp_port = int(app.config.get('MAIL_PORT', 587))
        smtp_user = app.config.get('MAIL_USERNAME')
        smtp_pass = app.config.get('MAIL_PASSWORD')
        sender_email = app.config.get('MAIL_DEFAULT_SENDER', smtp_user)

        if not smtp_user or not smtp_pass:
            logger.warning("⚠️ [EMAIL OMITIDO] Credenciais de SMTP não configuradas.")
            return False

        msg = MIMEMultipart()
        msg['From'] = sender_email
        msg['To'] = email_destino
        msg['Subject'] = Header(assunto or '', 'utf-8')
        msg.attach(MIMEText(mensagem or '', 'plain', 'utf-8'))

        with smtplib.SMTP(smtp_server, smtp_port, timeout=15) as server:
            server.starttls()
            server.login(smtp_user, smtp_pass)
            server.send_message(msg)

        logger.info(f"📧 [E-MAIL ENVIADO] Sucesso para {email_destino}")
        return True

    @staticmethod
    def _enviar_mensageria_api(app, tipo: str, numero: str, mensagem: str) -> bool:
        """
        Ponto único de envio de mensageria (WhatsApp/SMS) delegando ao WhatsappService.
        """
        WhatsappService = None
        for caminho in (
                "feedin.modules.agenda.services.whatsapp_service",
                "feedin.services.whatsapp_service",
                "whatsapp_service",
        ):
            try:
                modulo = __import__(caminho, fromlist=["WhatsappService"])
                WhatsappService = getattr(modulo, "WhatsappService", None)
                if WhatsappService is not None:
                    break
            except ImportError:
                continue

        if WhatsappService is None:
            logger.error(
                "[GATEWAY ERRO] Falha ao enviar por %s para %s: WhatsappService não encontrado em feedin.modules.agenda.services.whatsapp_service",
                tipo,
                numero,
            )
            return False

        return WhatsappService.enviar_texto(app, tipo, numero, mensagem)

    @staticmethod
    def contar_nao_lidas(empresa_id: int, usuario_id: str, papel: str) -> int:
        uuid_val = _resolver_usuario_uuid(usuario_id)
        return AghNotificacao.query.filter_by(
            empresa_id=empresa_id,
            destinatario_id=uuid_val,
            papel_destinatario=papel,
            lida=False
        ).count()


# =========================================================================
# 🏢 2. SERVIÇO DE NOTIFICAÇÕES DO MÓDULO EMPRESA (ESE)
# =========================================================================
class EseNotificacaoService:

    @staticmethod
    def criar_notificacao(
            modulo_id: int,
            modulo_slug: str,
            empresa_id: int,
            destinatario_id: Any,
            tipo: str,
            categoria: str,
            titulo: str,
            mensagem: str,
            url_acao: Optional[str] = None,
            data_referencia: Optional[datetime] = None
    ) -> Optional[EseNotificacao]:
        """
        Registra notificações institucionais/operacionais do Módulo Empresa (tabela `ese_notificacoes`).
        """
        try:
            uuid_destinatario = _resolver_usuario_uuid(destinatario_id) if destinatario_id else None

            notificacao = EseNotificacao(
                modulo_id=modulo_id,
                modulo_slug=modulo_slug,
                empresa_id=empresa_id,
                destinatario_id=uuid_destinatario,
                tipo=tipo,
                categoria=categoria,
                titulo=titulo,
                mensagem=mensagem,
                url_acao=url_acao,
                data_referencia=data_referencia or datetime.now(TZ_BRASIL).date(),
                lida=False,
                created_at=datetime.now(TZ_BRASIL)
            )
            db.session.add(notificacao)
            db.session.commit()
            return notificacao
        except Exception as e:
            db.session.rollback()
            logger.error(f"[ERRO EseNotificacaoService]: Falha ao registrar notificação da Empresa - {str(e)}")
            return None


# =========================================================================
# 📝 TEMPLATES GLOBAIS DE LEMBRETES (FEEDIN)
# =========================================================================
TEMPLATES_LEMBRETE_PADRAO = {
    "48h": {
        "titulo": "📅 Faltam 2 dias para o seu agendamento!",
        "corpo": (
            "Olá, {nome_cliente}! Tudo bem?\n\n"
            "Passando para lembrar do seu agendamento no FeedIn marcado para {data_hora}"
            "{info_beneficiario}.\n\n"
            "💡 **Precisa alterar o horário?**\n"
            "Você pode reagendar sem custo até 24 horas antes do atendimento clicando no link: {link_reagendamento}\n\n"
            "Tenha um excelente dia!"
        )
    },
    "24h": {
        "titulo": "⏰ Confirmado: Seu agendamento é amanhã!",
        "corpo": (
            "Oi, {nome_cliente}! Amanhã é o dia do seu atendimento às {apenas_hora}"
            "{info_beneficiario}.\n\n"
            "📌 **Aviso Importante:**\n"
            "Para garantir a melhor experiência e organização da agenda, cancelamentos ou reagendamentos "
            "com menos de 24h de antecedência podem estar sujeitos às regras de retenção do estabelecimento.\n\n"
            "Confira os detalhes e a localização aqui: {link_reagendamento}"
        )
    },
    "3h": {
        "titulo": "🚗 É daqui a pouco! Estamos te esperando.",
        "corpo": (
            "Tudo pronto, {nome_cliente}?\n\n"
            "Seu agendamento é hoje às {apenas_hora}{info_beneficiario}.\n\n"
            "Contamos com a sua pontualidade! Se tiver qualquer imprevisto a caminho, acesse os detalhes e contatos de suporte pelo link: {link_reagendamento}"
        )
    }
}


def formatar_texto_beneficiario(beneficiario_id: Optional[int] = None) -> str:
    if not beneficiario_id:
        return ""

    beneficiario = db.session.get(ClienteBeneficiario, beneficiario_id)
    if not beneficiario:
        return ""

    if beneficiario.tipo_persona == 'veiculo':
        doc = f" (Placa/Doc: {beneficiario.documento_identificador})" if getattr(beneficiario,
                                                                                 'documento_identificador',
                                                                                 None) else ""
        return f" referente ao veículo {beneficiario.nome}{doc}"

    elif beneficiario.tipo_persona == 'pet':
        return f" referente ao Pet {beneficiario.nome}"

    elif beneficiario.tipo_persona == 'humano':
        return f" para o(a) dependente {beneficiario.nome}"

    return f" para {beneficiario.nome}"


def obter_mensagem_formatada(marco: str, dados: dict, empresa_id: Optional[int] = None) -> Tuple[str, str]:
    template = TEMPLATES_LEMBRETE_PADRAO.get(marco)

    if not template:
        raise ValueError(f"Marco de gatilho '{marco}' não configurado nos templates.")

    info_beneficiario = formatar_texto_beneficiario(dados.get("beneficiario_id"))

    titulo = template["titulo"]
    corpo = template["corpo"].format(
        nome_cliente=dados.get("nome_cliente", "Cliente"),
        data_hora=dados.get("data_hora", ""),
        apenas_hora=dados.get("apenas_hora", ""),
        info_beneficiario=info_beneficiario,
        link_reagendamento=dados.get("link_reagendamento", "https://feedin.com.br/meus-agendamentos")
    )

    return titulo, corpo


def resolver_canal_preferencial(cliente_id_or_uuid: Any) -> Tuple[Optional[str], Optional[str]]:
    """
    Localiza contatos elegíveis com consentimento LGPD.
    Aceita tanto o ID legado (`usuario_id`) quanto o UUID (`mod_cadastro_cliente.id`).
    """
    cliente = _resolver_cliente_cadastro(cliente_id_or_uuid)
    if not cliente:
        return None, None

    contatos = ClienteContato.query.filter_by(
        cliente_id=cliente.id,
        aceita_notificacao=True
    ).all()

    if not contatos:
        whatsapp_val = getattr(cliente, 'whatsapp', None)
        if whatsapp_val and str(whatsapp_val).strip():
            return 'whatsapp', _normalizar_destino_mensageria('whatsapp', whatsapp_val)
        email_val = getattr(cliente, 'email', None)
        if email_val and str(email_val).strip():
            return 'email', str(email_val).strip()
        return None, None

    contato_escolhido = next((c for c in contatos if getattr(c, 'is_padrao', False)), contatos[0])
    canal = (contato_escolhido.tipo or '').lower().strip()
    destino = _normalizar_destino_mensageria(canal, contato_escolhido.valor)
    return (canal, destino) if destino else (None, None)


def disparar_mensagem_cliente(
        agendamento_id: int,
        cliente_id: Any,
        marco_gatilho: str,
        dados_interpolacao: dict,
        empresa_id: int,
        beneficiario_id: Optional[int] = None
) -> bool:
    """
    Executa o disparo idempotente de lembretes automatizados da AGENDA:
    1. Resolve canal, valida LGPD e normaliza UUID do cadastro (`mod_cadastro_cliente.id`).
    2. Garante idempotência via trava em `EseLogMensagemAutomatica` (permitindo retry de falhas).
    3. Persiste a notificação In-App usando UUID.
    4. Envia via Gateway real e atualiza o log.
    """
    cliente_uuid = _resolver_cliente_uuid(cliente_id)
    canal, destinatario = resolver_canal_preferencial(cliente_uuid or cliente_id)
    uuid_notificacao = _resolver_usuario_uuid(cliente_uuid or cliente_id)

    if not cliente_uuid or not canal or not destinatario:
        logger.warning(
            f"[Lembretes] Cliente sem canal ativo/UUID válido (ref={cliente_id}, uuid_cliente={cliente_uuid})."
        )
        return False

    # 1. Trava de Idempotência (com recuperação controlada para 'falha')
    log_envio = EseLogMensagemAutomatica(
        referencia_id=agendamento_id,
        cliente_id=cliente_uuid,
        beneficiario_id=beneficiario_id,
        marco_gatilho=marco_gatilho,
        canal_envio=canal,
        destinatario=destinatario,
        status_envio='processando'
    )

    try:
        db.session.add(log_envio)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        existente = EseLogMensagemAutomatica.query.filter_by(
            referencia_id=agendamento_id,
            marco_gatilho=marco_gatilho,
            canal_envio=canal
        ).first()

        if existente and existente.status_envio == 'falha':
            existente.status_envio = 'processando'
            existente.destinatario = destinatario
            existente.detalhes_erro = None
            existente.data_envio = datetime.utcnow()
            try:
                db.session.commit()
                log_envio = existente
            except Exception as e:
                db.session.rollback()
                logger.error(f"[Lembretes] Falha ao reabrir log com falha #{agendamento_id}: {str(e)}")
                return False
        else:
            logger.info(
                f"[Lembretes] Lembrete '{marco_gatilho}' já em andamento/enviado para Agendamento #{agendamento_id}."
            )
            return False

    # 2. Formatação da mensagem (sem mutar o dicionário original)
    payload_fmt = dict(dados_interpolacao or {})
    payload_fmt['beneficiario_id'] = beneficiario_id
    titulo, mensagem_corpo = obter_mensagem_formatada(marco_gatilho, payload_fmt, empresa_id=empresa_id)

    # 3. Notificação In-App da Agenda (AGH) isolada para não bloquear o envio externo
    try:
        AghNotificacaoService.criar_notificacao(
            empresa_id=empresa_id,
            destinatario_id=uuid_notificacao,
            papel_destinatario='cliente',
            agendamento_id=agendamento_id,
            beneficiario_id=beneficiario_id,
            titulo=titulo,
            mensagem=mensagem_corpo,
            tipo_evento=f"lembrete_{marco_gatilho}",
            nivel="info"
        )
    except Exception as e:
        logger.warning(f"[Lembretes] Falha ao criar In-App para Agendamento #{agendamento_id}: {str(e)}")

    # 4. Gateway Externo real
    sucesso_envio = _enviar_para_gateway_externo(canal, destinatario, titulo, mensagem_corpo)

    if sucesso_envio:
        log_envio.status_envio = 'enviado'
        log_envio.detalhes_erro = None
    else:
        log_envio.status_envio = 'falha'
        log_envio.detalhes_erro = 'Falha de comunicação ou configuração com o gateway externo'

    log_envio.data_envio = datetime.utcnow()

    try:
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        logger.error(f"[Lembretes] Falha ao atualizar status final do log de envio #{agendamento_id}: {str(e)}")
        return False

    return sucesso_envio


def _enviar_para_gateway_externo(canal: str, destinatario: str, titulo: str, mensagem: str) -> bool:
    canal_norm = (canal or '').lower().strip()
    destino_norm = _normalizar_destino_mensageria(canal_norm, destinatario)

    if not destino_norm:
        logger.warning(f"[GATEWAY] Destino inválido para canal '{canal_norm}': {destinatario}")
        return False

    try:
        app_instance = current_app._get_current_object() if current_app else None
    except RuntimeError:
        app_instance = None

    if not app_instance:
        logger.error("[GATEWAY] Sem contexto ativo de aplicação Flask para envio externo.")
        return False

    try:
        if canal_norm == 'email':
            return AghNotificacaoService._enviar_email_smtp(app_instance, destino_norm, titulo, mensagem)
        if canal_norm in ('whatsapp', 'sms'):
            conteudo = f"{titulo}\n\n{mensagem}" if titulo else mensagem
            return AghNotificacaoService._enviar_mensageria_api(app_instance, canal_norm, destino_norm, conteudo)
        logger.warning(f"[GATEWAY] Canal não suportado: {canal_norm}")
        return False
    except Exception as e:
        logger.error(f"[GATEWAY ERRO] Falha ao enviar por {canal_norm} para {destino_norm}: {str(e)}")
        return False


def _buscar_colaborador_substituto_disponivel(
    empresa_id: int,
    agendamento: AghAgendamento,
    contrato_excluido_id: str
) -> Optional[ColaboradorContrato]:
    """
    Localiza outro colaborador ativo na empresa habilitado para todos os serviços
    do agendamento e com janela livre na mesma data/horário.
    """
    from feedin.modules.agenda.routes import calcular_slots_disponiveis_colaborador

    data_ag = agendamento.data_hora_inicio.date()
    hora_ini_ag = agendamento.data_hora_inicio.time()

    # Coleta serviços exigidos e duração total dos itens vinculados ao colaborador ausente
    itens_afetados = [
        it for it in (agendamento.itens or [])
        if str(getattr(it, 'colaborador_id_contrato', '')).strip() == str(contrato_excluido_id).strip()
    ]

    servicos_necessarios = set()
    for it in itens_afetados:
        srv_id = (
            getattr(it, 'servico_oferecido_id', None)
            or getattr(it, 'servico_id', None)
            or getattr(getattr(it, 'servico', None), 'id', None)
        )
        if srv_id is not None:
            servicos_necessarios.add(int(srv_id))

    duracao_total_min = sum(
        (
            getattr(getattr(it, 'servico', None), 'duracao_minutos', None)
            or getattr(getattr(it, 'servico', None), 'duracao_em_minutos', None)
            or getattr(getattr(it, 'servico', None), 'tempo_duracao', None)
            or 30
        )
        for it in itens_afetados
    ) or 30

    try:
        excluido_int = int(str(contrato_excluido_id).strip())
    except (ValueError, TypeError):
        excluido_int = None

    query_candidatos = ColaboradorContrato.query.filter(
        ColaboradorContrato.id_local == empresa_id,
        ColaboradorContrato.status_profissional == 'ativo',
    )
    if excluido_int is not None:
        query_candidatos = query_candidatos.filter(ColaboradorContrato.id != excluido_int)

    candidatos = query_candidatos.all()

    for candidato in candidatos:
        # 1. Verifica habilitação técnica nos serviços exigidos (serviço oferecido)
        if servicos_necessarios:
            habilitados = {
                int(sc.servico_oferecido_id)
                for sc in EseColaboradorServicoHabilidade.query.filter_by(
                    contrato_id=candidato.id
                ).all()
                if sc.servico_oferecido_id is not None
            }
            if not servicos_necessarios.issubset(habilitados):
                continue

        # 2. Reutiliza o motor de disponibilidade já corrigido para validar escala, exceções e conflitos
        slots_livres = calcular_slots_disponiveis_colaborador(
            empresa_id=empresa_id,
            contrato_id=candidato.id,
            data_alvo=data_ag,
            duracao_minutos_override=duracao_total_min
        )

        if hora_ini_ag.strftime("%H:%M") in slots_livres:
            return candidato

    return None


def _notificar_cliente_impactado(
    agendamento: AghAgendamento,
    titulo: str,
    mensagem: str,
    tipo_evento: str,
    payload_extra: Dict[str, Any]
) -> None:
    """
    Envia notificação In-App (para usuários com UUID) e dispara WhatsApp/E-mail
    (incluindo fallback para clientes avulsos via ModFilaAtivacaoCliente).
    """
    cliente_id = getattr(agendamento, 'cliente_id', None)
    uuid_cliente = _resolver_usuario_uuid(cliente_id) if cliente_id else None

    if uuid_cliente:
        AghNotificacaoService.criar_notificacao(
            empresa_id=agendamento.empresa_id,
            destinatario_id=uuid_cliente,
            papel_destinatario='cliente',
            agendamento_id=agendamento.id,
            beneficiario_id=getattr(agendamento, 'beneficiario_id', None),
            titulo=titulo,
            mensagem=mensagem,
            tipo_evento=tipo_evento,
            nivel="warning",
            payload_extra=payload_extra
        )

        canal, destino = resolver_canal_preferencial(cliente_id)
    else:
        # Fallback para agendamento avulso sem conta vinculada
        from feedin.modules.auth.models import ModFilaAtivacaoCliente
        canal, destino = None, None
        fila = ModFilaAtivacaoCliente.query.filter_by(agendamento_id=agendamento.id).first()
        if fila and getattr(fila, 'whatsapp', None):
            canal = 'whatsapp'
            destino = _normalizar_destino_mensageria('whatsapp', fila.whatsapp)

    if canal and destino and current_app:
        app_instance = current_app._get_current_object()
        thread = threading.Thread(
            target=AghNotificacaoService._disparar_canal_externo_bg,
            args=(app_instance, canal, destino, titulo, mensagem)
        )
        thread.daemon = True
        thread.start()

import logging
from datetime import datetime, timedelta, timezone
import click
from flask import current_app, url_for
from flask.cli import with_appcontext

from feedin.modules.agenda.services.notificacao_service import disparar_mensagem_cliente
from feedin.modules.agenda.models import AghAgendamento

logger = logging.getLogger(__name__)

# Configuração dos marcos de disparo (em horas) e tolerância (em minutos)
MARCOS_GATILHO = {
    "48h": 48,
    "24h": 24,
    "3h": 3,
}
TOLERANCIA_MINUTOS = 15


def _para_utc_naive(dt: datetime) -> datetime:
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def buscar_agendamentos_na_janela(horas_antecedencia: int, agora_utc_naive: datetime):
    """
    Calcula a janela de tempo esperada [alvo - tolerancia, alvo + tolerancia]
    e busca os agendamentos ativos vinculados a cliente (UUID CHAR(36)).
    """
    alvo = agora_utc_naive + timedelta(hours=horas_antecedencia)
    inicio_janela = alvo - timedelta(minutes=TOLERANCIA_MINUTOS)
    fim_janela = alvo + timedelta(minutes=TOLERANCIA_MINUTOS)

    query = AghAgendamento.query.filter(
        AghAgendamento.data_hora_inicio >= inicio_janela,
        AghAgendamento.data_hora_inicio <= fim_janela,
        AghAgendamento.status.in_(["confirmado", "agendado"]),
        AghAgendamento.cliente_id.isnot(None),
    )

    return query.all()


def _montar_link_reagendamento(agendamento) -> str:
    slug_empresa = (
        agendamento.empresa.slug
        if (
            getattr(agendamento, "empresa", None)
            and getattr(agendamento.empresa, "slug", None)
        )
        else "geral"
    )

    try:
        return url_for(
            "agenda.agendar",
            slug_empresa=slug_empresa,
            reagendar_id=agendamento.id,
            _external=True,
        )
    except Exception:
        base_url = (current_app.config.get("APP_BASE_URL") or "").rstrip("/")
        caminho = f"/agenda/{slug_empresa}/agendar?reagendar_id={agendamento.id}"
        return f"{base_url}{caminho}" if base_url else caminho


def processar_varredura_lembretes():
    """
    Executa o ciclo completo de varredura para cada marco configurado (48h, 24h, 3h).
    Retorna um dicionário resumido com as estatísticas do processamento.
    """
    agora_utc = datetime.now(timezone.utc)
    agora_naive = _para_utc_naive(agora_utc)
    estatisticas = {"processados": 0, "enviados": 0, "ignorados": 0, "erros": 0}

    logger.info(
        "[WORKER LEMBRETES] Iniciando varredura às %s UTC",
        agora_utc.strftime("%Y-%m-%d %H:%M:%S"),
    )

    for marco, horas in MARCOS_GATILHO.items():
        agendamentos = buscar_agendamentos_na_janela(horas, agora_naive)
        logger.info(
            "[WORKER LEMBRETES] Marco '%s': %s agendamento(s) encontrado(s).",
            marco,
            len(agendamentos),
        )

        for agendamento in agendamentos:
            cliente_uuid = (getattr(agendamento, "cliente_id", None) or "").strip()
            if len(cliente_uuid) != 36:
                logger.debug(
                    "[WORKER LEMBRETES] Agendamento #%s ignorado no marco '%s' (avulso/sem UUID CHAR(36)).",
                    getattr(agendamento, "id", "N/A"),
                    marco,
                )
                continue

            estatisticas["processados"] += 1

            try:
                dt_formatada = agendamento.data_hora_inicio.strftime("%d/%m/%Y às %H:%M")
                hora_formatada = agendamento.data_hora_inicio.strftime("%H:%M")
                link_reagendamento = _montar_link_reagendamento(agendamento)

                nome_cliente = "Cliente"
                if getattr(agendamento, "cliente", None):
                    nome_raw = (
                        getattr(agendamento.cliente, "nome_completo", None)
                        or getattr(agendamento.cliente, "nome", None)
                        or "Cliente"
                    ).strip()
                    if nome_raw:
                        nome_cliente = nome_raw.split()[0]

                dados_interpolacao = {
                    "nome_cliente": nome_cliente,
                    "data_hora": dt_formatada,
                    "apenas_hora": hora_formatada,
                    "link_reagendamento": link_reagendamento,
                }

                beneficiario_id = getattr(agendamento, "beneficiario_id", None)

                sucesso = disparar_mensagem_cliente(
                    agendamento_id=agendamento.id,
                    cliente_id=cliente_uuid,
                    marco_gatilho=marco,
                    dados_interpolacao=dados_interpolacao,
                    empresa_id=agendamento.empresa_id,
                    beneficiario_id=beneficiario_id,
                )

                if sucesso:
                    estatisticas["enviados"] += 1
                else:
                    estatisticas["ignorados"] += 1

            except Exception as e:
                estatisticas["erros"] += 1
                logger.error(
                    "[WORKER LEMBRETES] Erro ao processar Agendamento #%s no marco '%s': %s",
                    getattr(agendamento, "id", "N/A"),
                    marco,
                    str(e),
                    exc_info=True,
                )

    logger.info(
        "[WORKER LEMBRETES] Varredura concluída. "
        "Enviados: %s | Ignorados/Duplicados: %s | Erros: %s",
        estatisticas["enviados"],
        estatisticas["ignorados"],
        estatisticas["erros"],
    )

    return estatisticas


@click.command("executar-lembretes")
@with_appcontext
def executar_lembretes_command():
    """Comando da CLI para varredura e envio de lembretes automáticos."""
    click.echo("⏰ Iniciando o robô de varredura de lembretes...")
    resumo = processar_varredura_lembretes()
    click.echo(
        f"✅ Concluído! Enviados: {resumo['enviados']} | "
        f"Ignorados/Já processados: {resumo['ignorados']} | "
        f"Erros: {resumo['erros']}"
    )


def init_app(app):
    """Registra o comando CLI na aplicação Flask."""
    app.cli.add_command(executar_lembretes_command)
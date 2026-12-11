from zoneinfo import ZoneInfo
from datetime import datetime, timedelta, timezone, date, time
from decimal import Decimal
from sqlalchemy import func, or_, and_
from flask import current_app

from feedin import database as db

# Modelos do Módulo Empresa
from feedin.modules.empresa.models import (
    ColaboradorContrato, EseExcecaoCalendario, EseServicoOferecido,
    EseColaboradorServicoHabilidade, EseHorarioFuncionamento,
    EscalaTrabalhoColaborador, EseNotificacao, EseRegraPontuacao, ModClientePontos,
    CadastroFeriado, EmpresaCalendarioExcecao,
)

# Modelos do Módulo Agenda (Duplicidade de AghOcorrenciaCliente removida)
from feedin.modules.agenda.models import (
    AghAgendamento, AghConfiguracaoAgenda, AghOcorrenciaCliente,
    AghSolicitacaoReagendamento, AghAgendamentoItem, AghAgendamentoEncerramento, AghHistoricoPresenca,
    AghNotificacao,
)

# Modelos Core
from feedin.models import ModulosSistema

# Fuso horário padrão do sistema
TZ_BRASIL = ZoneInfo('America/Sao_Paulo')


def _encontrar_colaborador_apto(empresa_id, servico_id, inicio_slot, fim_slot, ignorar_agendamento_id=None,
                                profissional_id_forcado=None):
    """
    Encontra um colaborador apto e disponível para o serviço no intervalo especificado,
    permitindo que o término ultrapasse o encerramento do expediente (atendimento com portas fechadas).
    """
    # 🛡️ Normalização estrita de timezone (remove tzinfo para padronizar as comparações)
    if inicio_slot and inicio_slot.tzinfo:
        inicio_slot = inicio_slot.replace(tzinfo=None)
    if fim_slot and fim_slot.tzinfo:
        fim_slot = fim_slot.replace(tzinfo=None)

    if profissional_id_forcado and str(profissional_id_forcado).strip() in ('', 'None', 'undefined'):
        profissional_id_forcado = None

    habilidades = EseColaboradorServicoHabilidade.query.filter_by(
        servico_oferecido_id=servico_id
    ).all()

    contratos_aptos_ids = [h.contrato_id for h in habilidades]
    if not contratos_aptos_ids:
        return None

    query_contratos = ColaboradorContrato.query.filter(
        ColaboradorContrato.id.in_(contratos_aptos_ids),
        ColaboradorContrato.id_local == empresa_id,
        ColaboradorContrato.status_profissional == 'ativo'
    )

    if profissional_id_forcado:
        query_contratos = query_contratos.filter_by(id=profissional_id_forcado)

    contratos = query_contratos.all()
    if not contratos:
        return None

    data_consulta_date = inicio_slot.date()
    dia_semana_py = data_consulta_date.weekday()
    dias_validos = [dia_semana_py, dia_semana_py + 1, str(dia_semana_py), str(dia_semana_py + 1)]

    for contrato in contratos:
        c_id = contrato.id

        excecao_colab = EseExcecaoCalendario.query.filter(
            EseExcecaoCalendario.empresa_id == empresa_id,
            EseExcecaoCalendario.contrato_id == c_id,
            EseExcecaoCalendario.ativo == True,
            EseExcecaoCalendario.data_inicio <= data_consulta_date,
            or_(EseExcecaoCalendario.data_fim >= data_consulta_date, EseExcecaoCalendario.data_fim.is_(None))
        ).first()

        if excecao_colab and not excecao_colab.trabalha and not excecao_colab.considera_horario:
            continue

        escala = EscalaTrabalhoColaborador.query.filter(
            EscalaTrabalhoColaborador.contrato_id == c_id,
            EscalaTrabalhoColaborador.ativo == True,
            or_(EscalaTrabalhoColaborador.data_inicio.is_(None),
                EscalaTrabalhoColaborador.data_inicio <= data_consulta_date),
            or_(EscalaTrabalhoColaborador.data_fim.is_(None), EscalaTrabalhoColaborador.data_fim >= data_consulta_date),
            or_(EscalaTrabalhoColaborador.dia_semana.in_(dias_validos), EscalaTrabalhoColaborador.dia_semana.is_(None))
        ).first()

        if not escala:
            continue

        inicio_colab = datetime.combine(data_consulta_date, escala.inicio_expediente)
        fim_colab = datetime.combine(data_consulta_date, escala.fim_expediente)

        # 🎯 AJUSTE APLICADO: Apenas o INÍCIO precisa respeitar o expediente do turno
        if inicio_slot < inicio_colab or inicio_slot >= fim_colab:
            continue

        if escala.inicio_intervalo and escala.fim_intervalo:
            ini_intervalo = datetime.combine(data_consulta_date, escala.inicio_intervalo)
            fim_intervalo = datetime.combine(data_consulta_date, escala.fim_intervalo)
            if inicio_slot < fim_intervalo and fim_slot > ini_intervalo:
                continue

        query_conflito = AghAgendamentoItem.query.join(
            AghAgendamento, AghAgendamentoItem.agendamento_id == AghAgendamento.id
        ).filter(
            AghAgendamentoItem.colaborador_id_contrato == c_id,
            AghAgendamentoItem.data_hora_inicio < fim_slot,
            AghAgendamentoItem.data_hora_fim > inicio_slot,
            AghAgendamento.status != 'cancelado'
        )

        if ignorar_agendamento_id:
            query_conflito = query_conflito.filter(AghAgendamentoItem.agendamento_id != ignorar_agendamento_id)

        conflito = query_conflito.first()
        if not conflito:
            return c_id

    return None


def obter_colaboradores_e_horarios_disponiveis(empresa_id, data_consulta, servico_ids=None, profissional_id=None):
    """
    Motor de Busca do FeedIn (Otimizado - Batch Querying na Memória):
    Determina os colaboradores aptos e os slots de horários livres para agendamento.

    Retorna uma tupla: (lista_horarios_formatados, dict_colaboradores_por_servico)
    """
    # 🛡️ NORMALIZAÇÃO SEGURA: Garante que data_consulta seja sempre um objeto date puro
    data_consulta_date = data_consulta.date() if isinstance(data_consulta, datetime) else data_consulta

    print(f"\n==================================================")
    print(f"🔎 [DEBUG SERVICE] Iniciando motor para Empresa ID: {empresa_id}, Data: {data_consulta_date}")
    print(f"==================================================")

    agora_local = datetime.now(TZ_BRASIL).replace(tzinfo=None)
    dia_semana_py = data_consulta_date.weekday()  # 0 = Segunda, 6 = Domingo

    # --------------------------------------------------------------------------
    # 0. VALIDAÇÃO DE FERIADOS E EXCEÇÕES CORPORATIVAS
    # --------------------------------------------------------------------------
    feriado_consulta = CadastroFeriado.query.filter_by(data=data_consulta_date).first()
    if feriado_consulta:
        print(f"  📌 [FERIADO ENCONTRADO] Nome: {feriado_consulta.nome} em {data_consulta_date}")
    else:
        print(f"  ℹ️ [FERIADO] Nenhum feriado oficial cadastrado para {data_consulta_date}")

    excecao_calendario_direta = EmpresaCalendarioExcecao.query.filter_by(
        empresa_id=empresa_id,
        data_excecao=data_consulta_date
    ).first()

    if excecao_calendario_direta:
        print(f"  🏢 [EXCEÇÃO EMPRESA] Encontrada! Trabalha no dia? {excecao_calendario_direta.trabalha_no_dia}")
    else:
        print(f"  ℹ️ [EXCEÇÃO EMPRESA] Nenhuma exceção cadastrada para esta empresa nesta data.")

    excecao_empresa = EseExcecaoCalendario.query.filter(
        EseExcecaoCalendario.empresa_id == empresa_id,
        EseExcecaoCalendario.contrato_id.is_(None),
        EseExcecaoCalendario.ativo == True,
        EseExcecaoCalendario.data_inicio <= data_consulta_date,
        or_(EseExcecaoCalendario.data_fim >= data_consulta_date, EseExcecaoCalendario.data_fim.is_(None))
    ).first()

    empresa_fechada_por_feriado = False

    if feriado_consulta:
        trabalha_excecao = False
        if excecao_calendario_direta and excecao_calendario_direta.trabalha_no_dia:
            trabalha_excecao = True
        elif excecao_empresa and (
            getattr(excecao_empresa, 'trabalha', False)
            or getattr(excecao_empresa, 'considera_horario', False)
        ):
            trabalha_excecao = True

        if not trabalha_excecao:
            empresa_fechada_por_feriado = True

    if excecao_calendario_direta and not excecao_calendario_direta.trabalha_no_dia:
        empresa_fechada_por_feriado = True

    if empresa_fechada_por_feriado:
        print(
            f"  ❌ [BLOQUEIO DE FERIADO/EXCEÇÃO] Empresa fechada na data {data_consulta_date}. Retornando lista vazia!")
        return [], {}

    print(f"  ✅ [LIBERADO] Data passou na regra de feriados/exceções. Seguindo para busca de colaboradores...")

    # --------------------------------------------------------------------------
    # 1. FILTRAGEM DE ELEGIBILIDADE MULTI-PROFISSIONAL (POR SERVIÇO)
    # --------------------------------------------------------------------------
    query_contratos = ColaboradorContrato.query.filter_by(
        id_local=empresa_id,
        status_profissional='ativo'
    )
    if profissional_id and str(profissional_id).strip() not in ('', 'None', 'undefined', '0'):
        query_contratos = query_contratos.filter_by(id=str(profissional_id).strip())

    contratos_base = query_contratos.all()
    if not contratos_base:
        return [], {}

    contratos_dict = {str(c.id).strip(): c for c in contratos_base}
    contratos_ids = list(contratos_dict.keys())

    colaboradores_por_servico = {}
    contratos_elegiveis_ids = set()

    if servico_ids:
        habilidades = EseColaboradorServicoHabilidade.query.filter(
            EseColaboradorServicoHabilidade.contrato_id.in_(contratos_ids),
            EseColaboradorServicoHabilidade.servico_oferecido_id.in_(servico_ids)
        ).all()

        for h in habilidades:
            c_id_limpo = str(h.contrato_id).strip()
            if c_id_limpo in contratos_dict:
                colaboradores_por_servico.setdefault(h.servico_oferecido_id, []).append(
                    contratos_dict[c_id_limpo]
                )
                contratos_elegiveis_ids.add(c_id_limpo)

        contratos_ids = list(contratos_elegiveis_ids)

        print(f"  🔍 [DEBUG MOTOR MULTI] Serviços solicitados: {servico_ids}")
        print(f"  🔍 [DEBUG MOTOR MULTI] Contratos habilitados encontrados: {contratos_ids}")

        if not contratos_ids:
            print(f"  ❌ [MOTOR] Nenhum profissional possui habilidade cadastrada para os serviços solicitados.")
            return [], {}
    else:
        for c in contratos_base:
            colaboradores_por_servico.setdefault(0, []).append(c)

    # --------------------------------------------------------------------------
    # 2. CALCULAR DURAÇÃO TOTAL DOS SERVIÇOS
    # --------------------------------------------------------------------------
    duracao_total_min = 30
    if servico_ids:
        servicos = EseServicoOferecido.query.filter(
            EseServicoOferecido.id.in_(servico_ids),
            EseServicoOferecido.empresa_id == empresa_id
        ).all()
        if servicos:
            def _to_minutes(s):
                d = getattr(s, 'duracao_minutos', None) or getattr(s, 'tempo_duracao', None)
                if isinstance(d, int):
                    return d
                if hasattr(d, 'hour'):
                    return d.hour * 60 + d.minute
                return 30

            duracao_total_min = sum(_to_minutes(s) for s in servicos)

    duracao_delta = timedelta(minutes=duracao_total_min)
    passo_slot = timedelta(minutes=30)

    # --------------------------------------------------------------------------
    # 3. JANELA DE FUNCIONAMENTO DA EMPRESA (ESTRITAMENTE CONFIGURADA)
    # --------------------------------------------------------------------------
    janelas_empresa = []
    bloqueio_parcial_empresa = None

    if excecao_empresa:
        if excecao_empresa.considera_horario and excecao_empresa.hora_inicio_excecao and excecao_empresa.hora_fim_excecao:
            bloqueio_parcial_empresa = (
                datetime.combine(data_consulta_date, excecao_empresa.hora_inicio_excecao),
                datetime.combine(data_consulta_date, excecao_empresa.hora_fim_excecao),
            )
        elif not excecao_empresa.trabalha:
            return [], {}
        elif excecao_empresa.inicio_expediente and excecao_empresa.fim_expediente:
            janelas_empresa.append((
                datetime.combine(data_consulta_date, excecao_empresa.inicio_expediente),
                datetime.combine(data_consulta_date, excecao_empresa.fim_expediente)
            ))

    # Se não há janela especial definida, busca estritamente o horário configurado para ESTE dia da semana
    if not janelas_empresa:
        horario_dia_empresa = EseHorarioFuncionamento.query.filter_by(
            empresa_id=empresa_id,
            dia_semana=dia_semana_py
        ).first()

        # 🛑 REGRA DE OURO: Se o empresário não cadastrou nada para este dia, a empresa está FECHADA. Sem fallbacks!
        if not horario_dia_empresa or not horario_dia_empresa.horario_abertura or not horario_dia_empresa.horario_fechamento:
            print(
                f"  ❌ [EMPRESA FECHADA] Nenhum horário comercial configurado explicitamente para o dia da semana {dia_semana_py}.")
            return [], {}

        janelas_empresa.append((
            datetime.combine(data_consulta_date, horario_dia_empresa.horario_abertura),
            datetime.combine(data_consulta_date, horario_dia_empresa.horario_fechamento)
        ))

    # --------------------------------------------------------------------------
    # 4. CARREGAMENTO EM LOTE (BATCH LOADING EM MEMÓRIA)
    # --------------------------------------------------------------------------
    inicio_dia = datetime.combine(data_consulta_date, time.min)
    fim_dia = datetime.combine(data_consulta_date, time.max)

    # A) Exceções dos Colaboradores
    excecoes_colab = EseExcecaoCalendario.query.filter(
        EseExcecaoCalendario.empresa_id == empresa_id,
        EseExcecaoCalendario.contrato_id.in_(contratos_ids),
        EseExcecaoCalendario.ativo == True,
        EseExcecaoCalendario.data_inicio <= data_consulta_date,
        or_(EseExcecaoCalendario.data_fim >= data_consulta_date, EseExcecaoCalendario.data_fim.is_(None))
    ).all()
    mapa_excecoes = {str(e.contrato_id).strip(): e for e in excecoes_colab}

    # B) Escalas de Trabalho
    dias_validos = [dia_semana_py, dia_semana_py + 1, str(dia_semana_py), str(dia_semana_py + 1)]

    escalas = EscalaTrabalhoColaborador.query.filter(
        EscalaTrabalhoColaborador.contrato_id.in_(contratos_ids),
        EscalaTrabalhoColaborador.ativo == True,
        or_(
            EscalaTrabalhoColaborador.data_inicio.is_(None),
            EscalaTrabalhoColaborador.data_inicio <= data_consulta_date
        ),
        or_(
            EscalaTrabalhoColaborador.data_fim.is_(None),
            EscalaTrabalhoColaborador.data_fim >= data_consulta_date
        ),
        or_(
            EscalaTrabalhoColaborador.dia_semana.in_(dias_validos),
            EscalaTrabalhoColaborador.dia_semana.is_(None)
        )
    ).all()

    mapa_escalas = {}
    ordem_prioridade = {'emergencial': 1, 'alternativo': 2, 'padrao': 3}
    for esc in sorted(escalas, key=lambda e: ordem_prioridade.get(getattr(e, 'tipo_escala', 'padrao'), 99)):
        c_id_limpo = str(esc.contrato_id).strip()
        if c_id_limpo not in mapa_escalas:
            mapa_escalas[c_id_limpo] = esc

    # C) Agendamentos / Ocupações dos Profissionais (QUERY E FILTRO DE STATUS CORRIGIDOS)
    resultados_ocupacao = db.session.query(
        AghAgendamentoItem
    ).join(
        AghAgendamento, AghAgendamentoItem.agendamento_id == AghAgendamento.id
    ).filter(
        AghAgendamentoItem.colaborador_id_contrato.in_(contratos_ids),
        AghAgendamentoItem.data_hora_inicio < fim_dia,
        AghAgendamentoItem.data_hora_fim > inicio_dia,
        db.func.lower(AghAgendamento.status) != 'cancelado',
        or_(
            db.func.lower(AghAgendamento.status) != 'soft_lock',
            and_(db.func.lower(AghAgendamento.status) == 'soft_lock', AghAgendamento.expira_em > agora_local)
        )
    ).all()

    mapa_ocupacoes = {}
    for item in resultados_ocupacao:
        c_id = str(item.colaborador_id_contrato).strip() if item.colaborador_id_contrato else None
        if not c_id:
            continue

        if c_id not in mapa_ocupacoes:
            mapa_ocupacoes[c_id] = []

        # 🎯 IGNORA APENAS SE O ITEM OU PAI FOR CANCELADO (Agendados / Em andamento BLOQUEIAM o slot)
        st_item = str(getattr(item, 'status_item', '')).lower().strip()
        if st_item in ['cancelado', 'cancelada']:
            continue

        if item.data_hora_inicio and item.data_hora_fim:
            inicio_efetivo = item.data_hora_inicio.replace(tzinfo=None) if item.data_hora_inicio.tzinfo else item.data_hora_inicio
            fim_efetivo = item.data_hora_fim.replace(tzinfo=None) if item.data_hora_fim.tzinfo else item.data_hora_fim

            if inicio_efetivo < fim_efetivo:
                mapa_ocupacoes[c_id].append((inicio_efetivo, fim_efetivo))

    # --------------------------------------------------------------------------
    # 5. DISPONIBILIDADE REAL E INTERSEÇÃO DE HORÁRIOS (VALIDADO POR PROFISSIONAL)
    # --------------------------------------------------------------------------
    horarios_consolidados = set()
    colaboradores_por_horario = {}

    print(f"\n🔍 [DEBUG MOTOR] Analisando bloqueios para {len(contratos_ids)} contratos em {data_consulta_date}")

    for c_id in contratos_ids:
        c_id = str(c_id).strip()
        excecao_colab = mapa_excecoes.get(c_id)
        if excecao_colab and not excecao_colab.trabalha and not excecao_colab.considera_horario:
            print(f"  🛑 [COLAB {c_id}] Bloqueado por exceção de folga integral.")
            continue

        escala_vigente = mapa_escalas.get(c_id)
        if not escala_vigente:
            print(f"  ⚠️ [COLAB {c_id}] Sem escala de trabalho vigente para o dia.")
            continue

        inicio_colab = datetime.combine(data_consulta_date, escala_vigente.inicio_expediente)
        fim_colab = datetime.combine(data_consulta_date, escala_vigente.fim_expediente)

        intervalo_inicio = datetime.combine(data_consulta_date,
                                            escala_vigente.inicio_intervalo) if escala_vigente.inicio_intervalo else None
        intervalo_fim = datetime.combine(data_consulta_date,
                                         escala_vigente.fim_intervalo) if escala_vigente.fim_intervalo else None

        bloqueios_brutos = mapa_ocupacoes.get(c_id, [])
        bloqueios = []
        for b_ini, b_fim in bloqueios_brutos:
            if b_ini and b_ini.tzinfo:
                b_ini = b_ini.replace(tzinfo=None)
            if b_fim and b_fim.tzinfo:
                b_fim = b_fim.replace(tzinfo=None)
            if b_ini and b_fim:
                bloqueios.append((b_ini, b_fim))

        if excecao_colab and excecao_colab.considera_horario and excecao_colab.hora_inicio_excecao and excecao_colab.hora_fim_excecao:
            b_ex_ini = datetime.combine(data_consulta_date, excecao_colab.hora_inicio_excecao)
            b_ex_fim = datetime.combine(data_consulta_date, excecao_colab.hora_fim_excecao)
            bloqueios.append((b_ex_ini, b_ex_fim))

        if bloqueio_parcial_empresa:
            bloqueios.append(bloqueio_parcial_empresa)

        atual = inicio_colab
        while atual + duracao_delta <= fim_colab:
            if data_consulta_date == agora_local.date() and atual <= agora_local:
                atual += passo_slot
                continue

            slot_inicio = atual
            slot_fim = atual + duracao_delta
            colisao = False

            dentro_janela_empresa = any(
                slot_inicio >= j_ini and slot_fim <= j_fim
                for j_ini, j_fim in janelas_empresa
            )
            if not dentro_janela_empresa:
                colisao = True

            if not colisao and intervalo_inicio and intervalo_fim:
                if slot_inicio < intervalo_fim and slot_fim > intervalo_inicio:
                    colisao = True

            if not colisao:
                for b_inicio, b_fim in bloqueios:
                    if slot_inicio < b_fim and slot_fim > b_inicio:
                        colisao = True
                        break

            if not colisao:
                hora_str = slot_inicio.strftime('%H:%M')
                horarios_consolidados.add(hora_str)

                if hora_str not in colaboradores_por_horario:
                    colaboradores_por_horario[hora_str] = []
                colaboradores_por_horario[hora_str].append(c_id)

            atual += passo_slot

    print(f"✅ [DEBUG MOTOR] Horários finais liberados: {sorted(list(horarios_consolidados))}\n")
    return sorted(list(horarios_consolidados)), colaboradores_por_servico

# --------------------------------------------------------------------------
# 🔔 HELPER DE ALERTA OPERACIONAL (Tabela `ese_notificacoes`)
# --------------------------------------------------------------------------
def registrar_alerta_falta_escala(empresa_id, data_consulta, motivo="escala"):
    """
    Registra notificação operacional na tabela ese_notificacoes quando um cliente
    tenta agendar em um dia sem disponibilidade de agenda/escala.
    """
    modulo_agenda = ModulosSistema.query.filter_by(slug="agenda", ativo=True).first()
    if not modulo_agenda:
        return

    data_fmt = data_consulta.strftime("%d/%m/%Y")
    data_iso = data_consulta.strftime("%Y-%m-%d")

    if motivo == "sem_colaboradores":
        titulo = f"Sem profissionais habilitados em {data_fmt}"
        mensagem = f"Um cliente tentou agendar para {data_fmt}, mas não há colaboradores ativos/habilitados para os serviços selecionados."
    elif motivo == "sem_horario_empresa":
        titulo = f"Sem expediente cadastrado em {data_fmt}"
        mensagem = f"Um cliente tentou agendar para {data_fmt}, mas a empresa não possui horário de funcionamento cadastrado para este dia."
    else:
        titulo = f"Sem escala em {data_fmt}"
        mensagem = f"Um cliente tentou agendar para {data_fmt}, mas nenhum colaborador habilitado possui escala ativa no dia."

    url_acao = f"/agenda/escalas?data={data_iso}"

    alerta_existente = EseNotificacao.query.filter_by(
        empresa_id=empresa_id,
        modulo_id=modulo_agenda.id,
        tipo="alerta_escala_vazia",
        data_referencia=data_consulta,
        lida=False
    ).first()

    if not alerta_existente:
        novo_alerta = EseNotificacao(
            modulo_id=modulo_agenda.id,
            modulo_slug=modulo_agenda.slug,
            empresa_id=empresa_id,
            destinatario_id=None,
            tipo="alerta_escala_vazia",
            categoria="operacional",
            titulo=titulo,
            mensagem=mensagem,
            url_acao=url_acao,
            data_referencia=data_consulta,
            lida=False,
            created_at=datetime.now(TZ_BRASIL)
        )
        db.session.add(novo_alerta)
        db.session.commit()


# --------------------------------------------------------------------------
# 🎯 PROCESSAMENTO DE PONTUALIDADE E CHECK-IN
# --------------------------------------------------------------------------
def processar_pontualidade_checkin(agendamento, data_hora_chegada):
    """
    Verifica se o cliente chegou no horário (ou dentro da tolerância) e credita
    os pontos correspondentes com base na regra ativa do estabelecimento.
    """
    if getattr(agendamento, 'elegivel_pontualidade', True) is False:
        return False

    regra = EseRegraPontuacao.query.filter_by(
        estabelecimento_id=agendamento.estabelecimento_id,
        gatilho_codigo='PONTUALIDADE',
        is_ativo=True
    ).first()

    if not regra:
        return False

    diferenca_minutos = (data_hora_chegada - agendamento.data_hora_inicio).total_seconds() / 60.0

    if diferenca_minutos <= regra.tolerancia_minutos:
        novo_credito = ModClientePontos(
            estabelecimento_id=agendamento.estabelecimento_id,
            cliente_id=agendamento.cliente_id,
            agendamento_id=agendamento.id,
            regra_id=regra.id,
            tipo_operacao='CREDITO',
            pontos=regra.pontos,
            descricao=f'Bônus de pontualidade - Agendamento #{agendamento.id}'
        )
        db.session.add(novo_credito)
        db.session.commit()
        return True

    return False


def processar_solicitacao_reagendamento(
        agendamento_atual: AghAgendamento,
        nova_data_hora: datetime,
        empresa,
        justificativa: str = None,
        is_colaborador: bool = False,
        novo_profissional_id: int = None,
        itens_servico: list = None
):
    """
    Processa a solicitação de reagendamento garantindo atualização in-place para
    atendimentos em aberto e preservação de histórico apenas para encerrados.
    """
    config = AghConfiguracaoAgenda.query.filter_by(empresa_id=empresa.id).first()

    minutos_antecedencia_empresa = config.antecedencia_minima_reagendamento_min if config else 120
    prazo_limite_dias = config.prazo_limite_reagendamento_dias if config else 7
    permitir_pos_horario = config.permitir_reagendamento_pos_horario if config else True

    agora_tz = datetime.now(TZ_BRASIL)
    agora_naive = agora_tz.replace(tzinfo=None)

    orig_inicio_naive = agendamento_atual.data_hora_inicio
    if orig_inicio_naive.tzinfo is not None:
        orig_inicio_naive = orig_inicio_naive.replace(tzinfo=None)

    agendamento_raiz = (
        AghAgendamento.query.get(agendamento_atual.agendamento_origem_id)
        if agendamento_atual.agendamento_origem_id
        else agendamento_atual
    )
    data_original_raiz = agendamento_raiz.data_hora_inicio.date()

    minutos_restantes = (orig_inicio_naive - agora_naive).total_seconds() / 60.0

    # Cálculo da data de expiração
    if minutos_restantes >= minutos_antecedencia_empresa:
        data_expiracao = nova_data_hora + timedelta(days=30)
    else:
        data_expiracao = agendamento_atual.data_hora_inicio + timedelta(days=prazo_limite_dias)

    # Fluxo do cliente
    if not is_colaborador:
        limite_30_dias = data_original_raiz + timedelta(days=30)
        if nova_data_hora.date() > limite_30_dias:
            return False, f'A nova data não pode exceder 30 dias da data do agendamento original ({limite_30_dias.strftime("%d/%m/%Y")}).', 'prazo_excedido'

        if orig_inicio_naive < agora_naive:
            if not permitir_pos_horario:
                return False, 'Esta empresa não permite reagendamentos após o horário agendado.', 'pos_horario_bloqueado'

            limite_carencia = orig_inicio_naive + timedelta(days=prazo_limite_dias)
            if agora_naive > limite_carencia:
                agendamento_atual.status = 'no_show_expirado'
                db.session.commit()
                return False, f'O prazo limite de {prazo_limite_dias} dias para reagendar este atendimento expirou.', 'expirado'

        if minutos_restantes < minutos_antecedencia_empresa:
            if not justificativa:
                return False, 'Reagendamentos com menos de 2h de antecedência exigem justificativa para análise.', 'requer_justificativa'

            solicitacao = AghSolicitacaoReagendamento(
                agendamento_id=agendamento_atual.id,
                nova_data=nova_data_hora.date(),
                novo_horario=nova_data_hora.time(),
                novo_profissional_id=novo_profissional_id or agendamento_atual.profissional_id,
                justificativa=justificativa,
                origem='cliente',
                fora_do_prazo=True,
                status_solicitacao='pendente',
                created_at=agora_tz
            )
            db.session.add(solicitacao)

            tipo_ocorrencia = 'REAGENDAMENTO_TARDIO' if minutos_restantes > 0 else 'NO_SHOW_REAGENDADO'
            ocorrencia = AghOcorrenciaCliente(
                cliente_id=agendamento_atual.cliente_id,
                empresa_id=empresa.id,
                agendamento_id=agendamento_atual.id,
                tipo_ocorrencia=tipo_ocorrencia,
                antecedencia_minutos=max(int(minutos_restantes), 0)
            )
            db.session.add(ocorrencia)

            db.session.commit()
            return True, 'Sua solicitação de reagendamento foi enviada para análise da equipe.', 'pendente_aprovacao'

    # Efetivação do agendamento
    try:
        if itens_servico:
            duracao_minutos_total = sum(i['duracao_minutos'] for i in itens_servico)
            duracao = timedelta(minutes=duracao_minutos_total)
        else:
            duracao = (
                agendamento_atual.data_hora_fim - agendamento_atual.data_hora_inicio
                if (agendamento_atual.data_hora_fim and agendamento_atual.data_hora_inicio)
                else timedelta(minutes=30)
            )

        nova_data_hora_fim = nova_data_hora + duracao
        profissional_alvo = novo_profissional_id or agendamento_atual.profissional_id

        # =========================================================================
        # DIAGNÓSTICO E DEFINIÇÃO DE STATUS (LISTA NEGRA DE ENCERRADOS)
        # =========================================================================
        status_atual = str(agendamento_atual.status).strip().lower() if agendamento_atual.status else 'confirmado'
        print(f"🔍 DEBUG REAGENDAMENTO [ID {agendamento_atual.id}] -> Status atual no banco: '{status_atual}'")

        # APENAS estes status reais de fim de ciclo devem gerar novo registro e histórico
        STATUS_ENCERRADOS = ['concluido', 'cancelado', 'finalizado', 'no_show_expirado', 'realizado']

        # Se NÃO estiver na lista de encerrados, está em aberto (atualiza in-place)
        esta_em_aberto = status_atual not in STATUS_ENCERRADOS

        # =========================================================================
        # VERIFICAÇÃO DE CONFLITO DE HORÁRIO (OVERLAP)
        # =========================================================================
        query_conflito = AghAgendamento.query.filter(
            AghAgendamento.profissional_id == profissional_alvo,
            ~AghAgendamento.status.in_(STATUS_ENCERRADOS),
            AghAgendamento.data_hora_inicio < nova_data_hora_fim,
            AghAgendamento.data_hora_fim > nova_data_hora
        )

        if esta_em_aberto:
            query_conflito = query_conflito.filter(AghAgendamento.id != agendamento_atual.id)

        conflito_existente = query_conflito.first()

        if conflito_existente:
            return False, f'O profissional já possui um atendimento agendado neste horário ({conflito_existente.data_hora_inicio.strftime("%d/%m/%Y às %H:%M")}). Escolha outro horário.', 'horario_ocupado'

        # =========================================================================
        # REGRA 1: SE EM ABERTO -> ATUALIZA IN-PLACE (SEM DUPLICAR)
        # =========================================================================
        if esta_em_aberto:
            agendamento_atual.data_hora_inicio = nova_data_hora
            agendamento_atual.data_hora_fim = nova_data_hora_fim
            if novo_profissional_id:
                agendamento_atual.profissional_id = novo_profissional_id

            if itens_servico:
                for item_antigo in list(agendamento_atual.itens):
                    db.session.delete(item_antigo)
                db.session.flush()

                for idx, item in enumerate(itens_servico, start=1):
                    db.session.add(AghAgendamentoItem(
                        agendamento_id=agendamento_atual.id,
                        servico_id=item['servico_id'],
                        profissional_id=item.get('colaborador_id') or agendamento_atual.profissional_id,
                        preco_unitario=item['preco_unitario'],
                        duracao_minutos=item['duracao_minutos'],
                        ordem_execucao=idx
                    ))
                agendamento_atual.recalcular_total()

            db.session.add(agendamento_atual)
            db.session.commit()
            return True, 'Agendamento atualizado com sucesso!', 'atualizado'

        # =========================================================================
        # REGRA 2: SE ENCERRADO/FINALIZADO -> CRIA NOVO REGISTRO E HISTÓRICO
        # =========================================================================
        else:
            agendamento_atual.status = 'reagendado'
            agendamento_atual.data_solicitacao_reagendamento = agora_tz

            novo_agendamento = AghAgendamento(
                empresa_id=empresa.id,
                cliente_id=agendamento_atual.cliente_id,
                beneficiario_id=agendamento_atual.beneficiario_id,
                profissional_id=profissional_alvo,
                valor_total=agendamento_atual.valor_total,
                data_hora_inicio=nova_data_hora,
                data_hora_fim=nova_data_hora_fim,
                agendamento_origem_id=agendamento_raiz.id,
                qtd_reagendamentos=(getattr(agendamento_atual, 'qtd_reagendamentos', 0) or 0) + 1,
                status='confirmado',
                tipo_origem='online',
                expira_em=data_expiracao,
                data_solicitacao_reagendamento=agora_tz,
                criado_em=agora_tz
            )
            db.session.add(novo_agendamento)
            db.session.flush()

            if itens_servico:
                for idx, item in enumerate(itens_servico, start=1):
                    db.session.add(AghAgendamentoItem(
                        agendamento_id=novo_agendamento.id,
                        servico_id=item['servico_id'],
                        profissional_id=item.get('colaborador_id') or novo_agendamento.profissional_id,
                        preco_unitario=item['preco_unitario'],
                        duracao_minutos=item['duracao_minutos'],
                        ordem_execucao=idx
                    ))
                novo_agendamento.recalcular_total()
            elif agendamento_atual.itens:
                for item_orig in agendamento_atual.itens:
                    db.session.add(AghAgendamentoItem(
                        agendamento_id=novo_agendamento.id,
                        servico_id=item_orig.servico_id,
                        profissional_id=item_orig.profissional_id or novo_agendamento.profissional_id,
                        preco_unitario=item_orig.preco_unitario,
                        duracao_minutos=item_orig.duracao_minutos,
                        ordem_execucao=item_orig.ordem_execucao
                    ))

            solicitacao_historico = AghSolicitacaoReagendamento(
                agendamento_id=agendamento_atual.id,
                novo_agendamento_id=novo_agendamento.id,
                nova_data=nova_data_hora.date(),
                novo_horario=nova_data_hora.time(),
                novo_profissional_id=novo_agendamento.profissional_id,
                justificativa=justificativa or ('Ajuste Operacional' if is_colaborador else 'Reagendamento no prazo.'),
                origem='colaborador' if is_colaborador else 'cliente',
                fora_do_prazo=(minutos_restantes < minutos_antecedencia_empresa),
                status_solicitacao='aprovada',
                analisado_em=agora_tz,
                created_at=agora_tz
            )
            db.session.add(solicitacao_historico)

            db.session.commit()
            return True, 'Atendimento anterior encerrado. Um novo agendamento foi criado com sucesso!', 'reagendado'

    except Exception as e:
        db.session.rollback()
        raise e


def montar_itens_agendamento(empresa_id, servicos_objs, data_hora_inicio, profissional_id_preferencial=None):
    """
    Monta a sequência de itens calculando horários e atribuindo o colaborador correto.
    """
    itens = []
    horario_cursor = data_hora_inicio

    for idx, srv in enumerate(servicos_objs, start=1):
        dur_min = getattr(srv, 'duracao_minutos', None) or getattr(srv, 'tempo_duracao', None) or 30

        colab_id = profissional_id_preferencial
        if not colab_id:
            _, colabs_aptos = obter_colaboradores_e_horarios_disponiveis(
                empresa_id=empresa_id,
                data_consulta=data_hora_inicio.date(),
                servico_ids=[srv.id]
            )
            colabs_lista = colabs_aptos.get(srv.id, [])
            colab_id = colabs_lista[0].id if colabs_lista else None

        fim_slot = horario_cursor + timedelta(minutes=dur_min)

        itens.append({
            'servico_id': srv.id,
            'colaborador_id': colab_id,
            'preco_unitario': float(getattr(srv, 'preco', 0.0) or 0.0),
            'duracao_minutos': dur_min,
            'ordem_execucao': idx,
            'data_hora_inicio': horario_cursor,
            'data_hora_fim': fim_slot
        })

        horario_cursor = fim_slot

    return itens


def registrar_falta_cliente_service(agendamento_id: int, usuario_id: int, empresa_id: int = None, motivo: str = None):
    """
    Regra de negócio centralizada para registro de ausência/não comparecimento (falta).
    """
    tz_sp = ZoneInfo('America/Sao_Paulo')
    agora_sp = datetime.now(tz_sp)

    agendamento = AghAgendamento.query.get(agendamento_id)
    if not agendamento:
        return False, 'Agendamento não encontrado.', 404

    emp_id = empresa_id or getattr(agendamento, 'empresa_id', None)

    try:
        # 1. Atualização do status operacional do agendamento
        agendamento.status = 'ausente_pendente'
        agendamento.marcado_como_ausente_em = agora_sp
        agendamento.marcado_como_ausente_por_id = usuario_id
        agendamento.updated_at = agora_sp

        # 2. Ficha de Encerramento (Auditoria)
        encerramento = AghAgendamentoEncerramento.query.filter_by(agendamento_id=agendamento.id).first()
        prof_id = getattr(agendamento, 'profissional_id', None) or getattr(agendamento, 'colaborador_contrato_id', None)

        if not encerramento:
            encerramento = AghAgendamentoEncerramento(
                agendamento_id=agendamento.id,
                empresa_id=emp_id,
                colaborador_contrato_id=prof_id
            )
            db.session.add(encerramento)

        encerramento.motivo_cancelamento = motivo or 'Cliente ausente / Não compareceu'
        encerramento.cancelado_por_id = usuario_id
        encerramento.data_cancelamento = agora_sp

        # 3. Log no Histórico de Presença
        if getattr(agendamento, 'cliente_id', None):
            historico_kwargs = {
                'cliente_id': agendamento.cliente_id,
                'agendamento_id': agendamento.id,
                'tipo_evento': 'falta_cliente',
                'data_hora_agendada': agendamento.data_hora_inicio,
                'data_hora_evento': agora_sp,
                'desvio_minutos': 0,
                'motivo': motivo or 'Cliente não compareceu ao horário agendado.'
            }

            if hasattr(AghHistoricoPresenca, 'estabelecimento_id'):
                historico_kwargs['estabelecimento_id'] = emp_id
            elif hasattr(AghHistoricoPresenca, 'empresa_id'):
                historico_kwargs['empresa_id'] = emp_id

            db.session.add(AghHistoricoPresenca(**historico_kwargs))

            # 4. Registro de Ocorrência Comportamental para Análise de Risco
            db.session.add(AghOcorrenciaCliente(
                cliente_id=agendamento.cliente_id,
                empresa_id=emp_id,
                agendamento_id=agendamento.id,
                tipo_ocorrencia='NO_SHOW',
                antecedencia_minutos=0
            ))

        # 5. Notificação Informativa
        destinatario_id = None
        if hasattr(agendamento, 'cliente') and agendamento.cliente:
            destinatario_id = getattr(agendamento.cliente, 'usuario_id', None) or getattr(agendamento.cliente, 'id_cadastro_cliente', None)
        if not destinatario_id:
            destinatario_id = getattr(agendamento, 'cliente_id', None)

        if destinatario_id:
            try:
                data_fmt = agendamento.data_hora_inicio.strftime('%d/%m às %H:%M') if agendamento.data_hora_inicio else "horário agendado"
                AghNotificacao.disparar(
                    empresa_id=emp_id,
                    destinatario_id=destinatario_id,
                    papel_destinatario='cliente',
                    agendamento_id=agendamento.id,
                    titulo="Ausência Registrada",
                    mensagem=f"O seu atendimento marcado para {data_fmt} foi assinalado como não comparecimento. Acesse a agenda caso deseje agendar um novo horário.",
                    tipo_evento="atraso_falta_cliente",
                    nivel="warning"
                )
            except Exception as err_notif:
                current_app.logger.warning(f"[AVISO NOTIFICAÇÃO] Falha ao enviar notificação de falta: {err_notif}")

        db.session.commit()
        return True, 'Falta registrada com sucesso.', 200

    except Exception as e:
        db.session.rollback()
        raise e
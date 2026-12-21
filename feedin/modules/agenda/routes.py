import os
import re
import secrets
import hashlib
import random
import logging
import json
import math
import traceback

from copy import deepcopy
import pytz
from zoneinfo import ZoneInfo
from datetime import datetime, timedelta, date, time, timezone
from feedin import csrf
from collections import defaultdict

from PIL import Image, ImageOps
from sqlalchemy import or_, distinct, exists, and_, func, case, Date

from sqlalchemy.orm import joinedload, selectinload, aliased

# 1. METODOLOGIAS DO FLASK & EXTENSÕES DE SESSÃO
from flask import (Blueprint, current_app, flash, jsonify, redirect, render_template, request, session,
                   url_for, send_from_directory, abort, make_response)
from flask_login import current_user, login_required, logout_user
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.utils import secure_filename

# 2. EXTENSÕES DE SEGURANÇA E CORE DO FEEDIN
from flask_bcrypt import check_password_hash, generate_password_hash
from feedin import database as db
from feedin import bcrypt  # Objetos centrais e extensões do Core
from feedin.middlewares import empresa_acesso_required

# 3. UTILS DO SISTEMA
import feedin.utils as utils
from feedin.utils import (converter_duracao_para_minutos, requer_modulo, verificar_e_atualizar_vigencia_modulo,
                          validar_limite_modulo, verificar_vinculo_modulo_ativo, limpar_mascara,)

# 4. 🧩 CONTRATO OFICIAL DO BLUEPRINT E QUERIES DO MÓDULO AGENDA
# Mantido em ÚNICO local para evitar duplicidade e desconexão de rotas
from feedin.modules.agenda import agenda_bp
from feedin.modules.agenda.queries import buscar_agendamentos_dia, buscar_metricas_diarias

# 5. FORMULÁRIOS (WTFORMS) - INTERNOS E INTER-MÓDULOS
from feedin.modules.agenda.forms import (
    FormHabilitarModulo,
    FormCadastroBalcao,
    FormColaborador,
    FormConfigMarca,
    FormCredenciamentoLocal,
    FormServico
)

# 6. 🗄️ PERSISTÊNCIA: MODELOS DO BANCO DE DADOS
# Modelos da Estrutura Base (Core)
from feedin.models import (
    HistoricoOcupacaoLocal, Local, Usuario, IdentidadeCivil,
    Epoca, VinculoUsuarioLocal, UsuarioLocalEpoca, Taxonomia, ModulosSistema,
)

# Modelos do módulo parceiro Auth
from feedin.modules.auth.models import (
    ModCadastroCliente, ModFilaAtivacaoCliente, AthAtribContexto, ModVinculoModulo
)

# Modelos específicos do próprio módulo Agenda
from feedin.modules.agenda.models import (
    AghAgendamento, AghAgendamentoItem, AghServico, AghAgendamentoRascunho, AghAgendamentoRascunhoItem,
    AghNotificacao,  AghConfiguracaoAgenda, AghAgendamentoEncerramento, AghHistoricoPresenca,
    AghSolicitacaoReagendamento, AghCancelamento, AghReordenacaoSolicitada,
    AghOcorrenciaCliente
)

from feedin.modules.estoque.models import (ProdutoCatalogo, EntradaEstoqueItem,)

from feedin.modules.pdv.models import (PdvComandaItem)

from feedin.modules.billing.models import (CobrancaPagamento)

from feedin.modules.rating.models import AvaliacaoUniversal

from feedin.modules.pdv.services.pdv_service import registrar_item_comanda_logic # ou de onde estiver a lógica do pdv

# Modelos do módulo parceiro Empresa necessários para regras de negócio da agenda
from feedin.modules.empresa.models import (
    EseEmpresa, UsuarioFavorito, ColaboradorContrato, EseExcecaoCalendario, CadastroFeriado,
    EseNotificacaoCliente, EseServicoOferecido, EseServicoPreco, EseColaboradorServicoHabilidade,
    EseHorarioFuncionamento, EmpresaCalendarioExcecao, EscalaTrabalhoColaborador, EseProcessoClaim,
    EseConviteColaborador, ClienteBeneficiario, ClienteContato, ClienteEndereco, EseNotificacao,
    EseRegraPontuacao, ModClientePontos, EseLogMensagemAutomatica, ModEmpresaModulo, EseRelacionamentoClienteEmpresa
)

from weasyprint import HTML
from feedin.modules.agenda.services.agendamento_service import (_encontrar_colaborador_apto, registrar_falta_cliente_service,)
from feedin.modules.agenda.services.renovacao_plano_service import (disparar_alerta_renovacao_empreendedor,)


logger = logging.getLogger(__name__)

# Fuso horário padrão do sistema
TZ_BRASIL = ZoneInfo('America/Sao_Paulo')

def resolver_foto_cliente_agenda(cliente_uuid):
    """
    Busca o cadastro do cliente pelo UUID.
    Garante o resgate da foto de perfil via vínculo ativo do módulo ou cadastro base,
    retornando a URL da foto, a inicial do nome para avatar e a instância do cliente.
    """
    if not cliente_uuid:
        return None, "C", None

    # 1. Recupera o cadastro base do cliente
    cad_cliente = ModCadastroCliente.query.get(str(cliente_uuid).strip())
    if not cad_cliente:
        return None, "C", None

    nome_ref = getattr(cad_cliente, 'nome', None) or getattr(cad_cliente, 'razao_social', None) or "Cliente"
    inicial = nome_ref[0].upper() if nome_ref else "C"

    # 2. Prioridade 1: Tenta extrair a foto direto do vinculo ativo no módulo 'agenda'
    cpf_hash = getattr(cad_cliente, 'cpf_hash', None)
    email = getattr(cad_cliente, 'email', None)

    try:
        vinculo = ModVinculoModulo.obter_vinculo_cliente(
            modulo_slug='agenda',
            cpf_hash=cpf_hash,
            email=email
        )
        if vinculo and getattr(vinculo, 'url_foto_perfil', None):
            return vinculo.url_foto_perfil, inicial, cad_cliente
    except Exception:
        pass  # Fallback para atributo direto em caso de oscilação

    # 3. Prioridade 2: Atributo direto de foto no cadastro base (se houver)
    foto_direta = getattr(cad_cliente, 'foto_url', None) or getattr(cad_cliente, 'url_foto_perfil', None) or getattr(cad_cliente, 'foto', None)
    if foto_direta:
        return foto_direta, inicial, cad_cliente

    # 4. Caso o cliente não possua foto cadastrada (retorna None para o JS renderizar o badge com a inicial)
    return None, inicial, cad_cliente


@agenda_bp.route(
    "/api/empresa/<int:empresa_id>/dias-desabilitados",
    methods=["GET"],
    strict_slashes=False,
)
def api_dias_desabilitados(empresa_id):
  """Retorna os dias da semana desabilitados e as datas bloqueadas em uma janela de 180 dias,

  combinando o calendário civil (nacional/estadual/municipal) com as regras
  da empresa.
  """

  from feedin.utils import _parse_profissional_id

  profissional_id = _parse_profissional_id(
      request.args.get("profissional_id")
  )
  hoje = date.today()
  limite_futuro = hoje + timedelta(days=180)

  # 1. Mapeamento geográfico para validação de feriados civis
  local = Local.query.get(empresa_id)
  uf_empresa = local.estado.strip().upper() if local and local.estado else None
  cidade_empresa = local.cidade.strip() if local and local.cidade else None

  locais_civis_validos = ["BR"]
  if uf_empresa:
    locais_civis_validos.append(uf_empresa)
  if cidade_empresa:
    locais_civis_validos.append(cidade_empresa)

  # 2. Definição da grade semanal (Empresa vs Profissional)
  if profissional_id:
    dias_com_escala = (
        db.session.query(EscalaTrabalhoColaborador.dia_semana)
        .filter(
            EscalaTrabalhoColaborador.contrato_id == profissional_id,
            EscalaTrabalhoColaborador.ativo == True,
        )
        .distinct()
        .all()
    )
    dias_abertos_set = {d[0] for d in dias_com_escala}
  else:
    dias_com_expediente = (
        db.session.query(EseHorarioFuncionamento.dia_semana)
        .filter_by(empresa_id=empresa_id)
        .distinct()
        .all()
    )
    dias_abertos_set = {d[0] for d in dias_com_expediente}

  dias_semana_fechados = [
      dia for dia in range(7) if dia not in dias_abertos_set
  ]

  # 3. Camada 1: Calendário Civil (Feriados Nacionais, Estaduais e Municipais)
  feriados_oficiais = CadastroFeriado.query.filter(
      CadastroFeriado.data >= hoje,
      CadastroFeriado.data <= limite_futuro,
      CadastroFeriado.abrangencia != "sazonal",
      or_(
          CadastroFeriado.abrangencia == "nacional",
          CadastroFeriado.localidade.in_(locais_civis_validos),
      ),
  ).all()

  datas_bloqueadas_set = {f.data for f in feriados_oficiais}

  # 4. Camada 2: Exceções e Sobreposições da Empresa
  excecoes_empresa = EmpresaCalendarioExcecao.query.filter(
      EmpresaCalendarioExcecao.empresa_id == empresa_id,
      EmpresaCalendarioExcecao.data_excecao >= hoje,
      EmpresaCalendarioExcecao.data_excecao <= limite_futuro,
  ).all()

  for exc in excecoes_empresa:
    if exc.trabalha_no_dia:
      datas_bloqueadas_set.discard(exc.data_excecao)
    else:
      datas_bloqueadas_set.add(exc.data_excecao)

  datas_bloqueadas = sorted(
      [d.strftime("%Y-%m-%d") for d in datas_bloqueadas_set]
  )

  return jsonify({
      "dias_semana_fechados": dias_semana_fechados,
      "datas_bloqueadas": datas_bloqueadas,
  })


def obter_hora_local():
    # Retorna o datetime exato no fuso horário de São Paulo / Brasília
    return datetime.now(ZoneInfo("America/Sao_Paulo"))

# Uso:
agora = obter_hora_local()
print(f"Data e Hora Atual: {agora.strftime('%Y-%m-%d %H:%M:%S')}")


@agenda_bp.route('/colaboradores/listar', methods=['GET'])
@agenda_bp.route('/empresa/<int:empresa_id>/colaboradores/listar', methods=['GET'])
@login_required
def listar_colaboradores(empresa_id=None):
    """📌 Rota robusta que trata o ID ausente e redireciona para a gestão de equipe."""

    # 1. Se o ID não veio na URL, tentamos resgatar da sessão ativa
    if not empresa_id:
        empresa_id = session.get('empresa_ativa_id')

    # 2. Se ainda assim não tivermos um ID, buscamos o primeiro contrato válido do usuário logado
    if not empresa_id and current_user.is_authenticated:
        primeiro_contrato = ColaboradorContrato.query.filter_by(
            usuario_id=current_user.id,
            status_profissional='ativo'
        ).first()
        if primeiro_contrato:
            empresa_id = primeiro_contrato.id_local

    if not empresa_id:
        flash("Nenhuma empresa selecionada para exibir os colaboradores.", "warning")
        return redirect(url_for('empresa.dashboard_geral'))

    # Redireciona diretamente para a tela de equipe e jornadas existente
    return redirect(url_for('empresa.equipe_jornadas', empresa_id=empresa_id))


# --------------------------------------------------------------------------
# 🗓️ ROTA: /api/horarios-disponiveis (BLINDADA E CORRIGIDA)
# --------------------------------------------------------------------------
@agenda_bp.route('/api/horarios-disponiveis', methods=['GET'])
def api_horarios_disponiveis():
    try:
        empresa_id = request.args.get('empresa_id', type=int)
        data_str = request.args.get('data') or request.args.get('data_agendamento')

        servico_ids_raw = request.args.getlist('servico_ids') or request.args.get('servico_ids')
        servico_ids = []
        if servico_ids_raw:
            if isinstance(servico_ids_raw, str):
                servico_ids = [int(s) for s in servico_ids_raw.replace(',', ' ').split() if s.isdigit()]
            elif isinstance(servico_ids_raw, list):
                for item in servico_ids_raw:
                    for s in str(item).replace(',', ' ').split():
                        if s.isdigit():
                            servico_ids.append(int(s))

        profissional_id = request.args.get('profissional_id') or request.args.get('colaborador_id')
        if profissional_id and str(profissional_id).strip() in ('', 'None', 'undefined', '0'):
            profissional_id = None

        if not empresa_id or not data_str:
            return jsonify({'sucesso': False, 'mensagem': 'Empresa e Data são obrigatórias.'}), 400

        data_limpa = str(data_str).strip().split('T')[0]

        try:
            data_consulta = datetime.strptime(data_limpa, '%Y-%m-%d').date()
        except ValueError:
            return jsonify({'sucesso': False, 'mensagem': f'Formato de data inválido: {data_str}'}), 400

        print(f"🔍 [DEBUG] Chamando motor para empresa={empresa_id}, data={data_consulta}, servicos={servico_ids}")

        resultado_motor = obter_colaboradores_e_horarios_disponiveis(
            empresa_id=empresa_id,
            data_consulta=data_consulta,
            servico_ids=servico_ids,
            profissional_id=profissional_id
        )

        if not resultado_motor:
            horarios_lista, colaboradores_por_servico = [], {}
        else:
            horarios_lista, colaboradores_por_servico = resultado_motor

        # Libera slots que faziam parte de atendimentos já concluídos/finalizados com antecedência
        inicio_dia = datetime.combine(data_consulta, time.min)
        fim_dia = datetime.combine(data_consulta, time.max)
        itens_concluidos = (
            db.session.query(AghAgendamentoItem)
            .join(AghAgendamento, AghAgendamentoItem.agendamento_id == AghAgendamento.id)
            .filter(
                AghAgendamento.empresa_id == empresa_id,
                AghAgendamentoItem.data_hora_inicio >= inicio_dia,
                AghAgendamentoItem.data_hora_inicio <= fim_dia,
                AghAgendamentoItem.status_item.in_(['concluido', 'finalizado', 'concluído']),
            )
            .all()
        )

        horarios_existentes = set()
        for h in (horarios_lista or []):
            val = h.get('horario') or h.get('hora') or h.get('hora_inicio') if isinstance(h, dict) else h
            if val:
                horarios_existentes.add(str(val).strip()[:5])

        slots_liberados = []
        for it in itens_concluidos:
            if profissional_id and str(getattr(it, 'colaborador_id_contrato', '') or '').strip() != str(profissional_id).strip():
                continue
            fim_real = getattr(it, 'data_hora_fim_real', None)
            fim_prev = getattr(it, 'data_hora_fim', None)
            if fim_real and fim_prev and fim_real < fim_prev and getattr(it, 'data_hora_inicio', None):
                slot_str = it.data_hora_inicio.strftime('%H:%M')
                if slot_str not in horarios_existentes:
                    horarios_existentes.add(slot_str)
                    slots_liberados.append(slot_str)

        if slots_liberados:
            horarios_lista = sorted(list(horarios_lista or []) + slots_liberados, key=lambda x: (
                x.get('horario') or x.get('hora') or x.get('hora_inicio') if isinstance(x, dict) else str(x)
            ))

        print(f"📦 [API HORÁRIOS] Retornando {len(horarios_lista)} horários para o dia {data_limpa}")

        colaboradores_seguro = {}
        if isinstance(colaboradores_por_servico, dict):
            for k, v in colaboradores_por_servico.items():
                lista_ids = []
                if v:
                    for c in v:
                        if hasattr(c, 'id'):
                            lista_ids.append(c.id)
                        elif isinstance(c, dict) and 'id' in c:
                            lista_ids.append(c['id'])
                        else:
                            lista_ids.append(c)
                colaboradores_seguro[str(k)] = lista_ids

        return jsonify({
            'sucesso': True,
            'horarios': horarios_lista,
            'colaboradores_por_servico': colaboradores_seguro
        }), 200

    except Exception as e:
        erro_completo = traceback.format_exc()
        print("--- ERRO GRAVE NA API DE HORARIOS ---")
        print(erro_completo)
        print("-------------------------------------")
        return jsonify({"sucesso": False, "erro": str(e), "detalhes": erro_completo}), 500


TEMPO_SOFT_LOCK_MINUTOS = 10


@agenda_bp.route('/empresa/<int:empresa_id>/balcao', methods=['GET'])
@login_required
def agenda_balcao(empresa_id):
    # 1. VALIDAÇÃO DE VIGÊNCIA DO MÓDULO (O Semáforo de Entrada)
    # Se o plano venceu, bloqueia a visualização do painel e avisa
    autorizado, aviso = verificar_e_atualizar_vigencia_modulo(empresa_id, 'agenda')
    if not autorizado:
        flash(aviso, "danger")
        return redirect(url_for('empresa.dashboard_geral'))  # ou tela de renovação

    empresa = EseEmpresa.query.get_or_404(empresa_id)
    hoje = datetime.now()

    profissionais_ativos = getattr(empresa, 'profissionais', [])
    eh_proprietario = True
    cargo_atribuicao = "Gerente" if eh_proprietario else "Profissional"
    contrato_ativo = None

    # Contagem de notificações pendentes para o balcão
    usuario_uuid_lower = str(current_user.id).strip().lower()
    total_notificacoes_nao_lidas = 0
    try:
        total_notificacoes_nao_lidas = AghNotificacao.query.filter(
            func.lower(AghNotificacao.destinatario_id) == usuario_uuid_lower,
            AghNotificacao.lida == False,
            or_(
                AghNotificacao.empresa_id == empresa_id,
                AghNotificacao.empresa_id.is_(None)
            )
        ).count()
    except Exception as e:
        print(f"DEBUG BALCAO EMPRESA: Erro ao contar notificações -> {e}")

    return render_template(
        'agenda/agenda_balcao.html',
        empresa=empresa,
        hoje=hoje,
        agora=hoje,
        cargo_atribuicao=cargo_atribuicao,
        eh_proprietario=eh_proprietario,
        contrato_ativo=contrato_ativo,
        profissionais_ativos=profissionais_ativos,
        total_notificacoes_nao_lidas=total_notificacoes_nao_lidas,
        metricas_hoje={'total': 0, 'pendentes': 0, 'concluidos': 0, 'cancelados': 0}
    )

# 2. ROTA DO BALCÃO (OPERAÇÃO / FRENTE DE LOJA)
# =========================================================================
@agenda_bp.route('/empresa/<int:empresa_id>/dashboard', methods=['GET'])
@login_required
@requer_modulo('agenda')
def dashboard_empresa(empresa_id):
    # =========================================================================
    # =========================================================================
    """
        📌 DASHBOARD OPERACIONAL DA EMPRESA (GRANULARIDADE POR ITEM COM SUPORTE A FOTOS DE COLABORADORES)
        """
    from feedin.modules.agenda import get_avatar_url

    empresa = EseEmpresa.query.get_or_404(empresa_id)
    agora_tz = datetime.now(ZoneInfo('America/Sao_Paulo')).replace(tzinfo=None)
    hoje = agora_tz.date()

    # =========================================================================
    # 🎯 CONSISTÊNCIA DE MÍDIA DA EMPRESA (LOGOMARCA)
    # =========================================================================
    raw_logo_empresa = (
            getattr(empresa, 'logo_url', None) or
            getattr(empresa, 'url_logo', None) or
            getattr(empresa, 'logo', None)
    )
    empresa_logo_url = get_avatar_url(raw_logo_empresa) if raw_logo_empresa else None

    # =========================================================================
    # 🎯 CONTROLE DE ACESSO E PERMISSÕES (COLABORADORCONTRATO)
    # =========================================================================
    usuario_uuid = str(getattr(current_user, 'id', getattr(current_user, 'uuid', ''))).strip().lower()

    contrato_colaborador = ColaboradorContrato.query.filter(
        ColaboradorContrato.id_local == empresa_id,
        ColaboradorContrato.id_cadastro_cliente == usuario_uuid,
        ColaboradorContrato.status_profissional == 'ativo'
    ).first()

    if not contrato_colaborador and hasattr(ColaboradorContrato, 'id_usuario'):
        try:
            contrato_colaborador = ColaboradorContrato.query.filter(
                ColaboradorContrato.id_local == empresa_id,
                ColaboradorContrato.id_usuario == current_user.id,
                ColaboradorContrato.status_profissional == 'ativo'
            ).first()
        except Exception:
            pass

    e_colaborador = contrato_colaborador is not None
    is_super_admin = bool(getattr(current_user, 'is_admin', False))

    papel_nivel = contrato_colaborador.papel_nivel if e_colaborador else 0
    e_gestor = (papel_nivel >= 600) or is_super_admin

    if not e_gestor and not e_colaborador:
        flash("Você não tem permissão para acessar a área operacional desta empresa.", "warning")
        return redirect(url_for('agenda.dashboard_cliente'))

    pode_gerenciar = e_gestor

    # =========================================================================
    # 🎯 LEITURA DOS FILTROS DE DATA E PROFISSIONAL E BLINDAGEM POR PERFIL
    # =========================================================================
    data_str = request.args.get('data')
    if data_str:
        try:
            data_filtro = datetime.strptime(data_str, '%Y-%m-%d').date()
        except ValueError:
            data_filtro = hoje
    else:
        data_filtro = hoje

    prof_id_param = request.args.get('profissional_id', type=str)

    if not pode_gerenciar:
        ids_filtro_sql = [str(contrato_colaborador.id)]
        prof_id_param = str(contrato_colaborador.id)
    else:
        ids_filtro_sql = [str(prof_id_param)] if prof_id_param else None

    prof_ids_permitidos_str = {str(x).strip().lower() for x in ids_filtro_sql} if ids_filtro_sql else None

    inicio_dia = datetime.combine(data_filtro, time.min)
    fim_dia = datetime.combine(data_filtro, time.max)

    # =========================================================================
    # 🎯 2. TEMPO MÍNIMO (T_min)
    # =========================================================================
    servicos_oferecidos = EseServicoOferecido.query.filter_by(empresa_id=empresa_id).all()
    duracoes_validas = [s.duracao_em_minutos for s in servicos_oferecidos if getattr(s, 'duracao_em_minutos', 0) > 0]
    tempo_minimo_empresa = min(duracoes_validas) if duracoes_validas else 30

    # =========================================================================
    # 🎯 2B. HIDRATAÇÃO DE SERVIÇOS E PREÇOS VIGENTES PARA O BALCÃO
    # =========================================================================
    precos_vigentes = EseServicoPreco.query.filter(
        EseServicoPreco.empresa_id == empresa_id,
        EseServicoPreco.novo_valor > 0
    ).all()
    mapa_precos_balcao = {p.taxonomia_id: float(p.novo_valor) for p in precos_vigentes}

    with db.session.no_autoflush:
        for srv in servicos_oferecidos:
            srv.preco_vigente = mapa_precos_balcao.get(getattr(srv, 'taxonomia_id', None), 0.0)
            srv.valor = srv.preco_vigente
            if not getattr(srv, 'nome', None) and getattr(srv, 'servico_taxonomia', None):
                srv.nome = srv.servico_taxonomia.nome

    # =========================================================================
    # 🎯 3. FILA OPERACIONAL EM TEMPO REAL
    # =========================================================================
    query_em_andamento = AghAgendamento.query.join(AghAgendamento.itens).filter(
        AghAgendamento.empresa_id == empresa_id,
        AghAgendamentoItem.status_item.in_(['em_atendimento', 'em_andamento']),
        AghAgendamento.data_hora_inicio >= inicio_dia,
        AghAgendamento.data_hora_inicio <= fim_dia
    )

    query_proximo_espera = AghAgendamento.query.filter(
        AghAgendamento.empresa_id == empresa_id,
        AghAgendamento.status.in_(['aguardando', 'confirmado', 'agendado', 'ausente_pendente']),
        AghAgendamento.data_hora_inicio >= inicio_dia,
        AghAgendamento.data_hora_inicio <= fim_dia
    )

    if ids_filtro_sql:
        query_em_andamento = query_em_andamento.filter(
            AghAgendamentoItem.colaborador_id_contrato.in_(ids_filtro_sql)
        )
        query_proximo_espera = query_proximo_espera.filter(
            AghAgendamento.itens.any(AghAgendamentoItem.colaborador_id_contrato.in_(ids_filtro_sql))
        )

    fila_operacional = {
        'em_andamento': query_em_andamento.distinct().order_by(AghAgendamento.data_hora_inicio.asc()).first(),
        'proximo': query_proximo_espera.distinct().order_by(AghAgendamento.data_hora_inicio.asc()).first()
    }

    # =========================================================================
    # 🎯 4. CONSULTA DE AGENDAMENTOS DO DIA FILTRADO
    # =========================================================================
    query_agendamentos = AghAgendamento.query.options(
        joinedload(AghAgendamento.cliente),
        joinedload(AghAgendamento.beneficiario),
        joinedload(AghAgendamento.itens).joinedload(AghAgendamentoItem.servico),
        joinedload(AghAgendamento.itens).joinedload(AghAgendamentoItem.profissional)
    ).filter(
        AghAgendamento.empresa_id == empresa_id,
        AghAgendamento.data_hora_inicio >= inicio_dia,
        AghAgendamento.data_hora_inicio <= fim_dia
    )

    if ids_filtro_sql:
        query_agendamentos = query_agendamentos.filter(
            AghAgendamento.itens.any(AghAgendamentoItem.colaborador_id_contrato.in_(ids_filtro_sql))
        )

    todos_agendamentos = query_agendamentos.all()

    # Mapeia nomes da fila de ativação por agendamento_id para atendimentos avulsos
    # Mapeia dados da fila de ativação por agendamento_id para atendimentos avulsos
    mapa_fila_por_agendamento = {}
    agendamento_ids_dia = [ag.id for ag in todos_agendamentos if getattr(ag, 'id', None) is not None]
    if agendamento_ids_dia and 'ModFilaAtivacaoCliente' in globals() and hasattr(ModFilaAtivacaoCliente,
                                                                                 'agendamento_id'):
        try:
            registros_fila = ModFilaAtivacaoCliente.query.filter(
                ModFilaAtivacaoCliente.agendamento_id.in_(agendamento_ids_dia)
            ).order_by(ModFilaAtivacaoCliente.id.asc()).all()
            for reg_fila in registros_fila:
                if reg_fila.agendamento_id is not None:
                    mapa_fila_por_agendamento[int(reg_fila.agendamento_id)] = {
                        'nome': str(reg_fila.nome).strip() if getattr(reg_fila, 'nome', None) else None,
                        'whatsapp': str(reg_fila.whatsapp).strip() if getattr(reg_fila, 'whatsapp', None) else None,
                    }
        except Exception as e:
            print(f"⚠️ [DASHBOARD AVULSO] Erro ao buscar ModFilaAtivacaoCliente: {e}")

    # =========================================================================
    # 🎯 5. APURAÇÃO DAS MÉTRICAS E MONTAGEM DA GRADE
    # =========================================================================
    agendamentos_ocupados = []

    metricas_hoje = {
        'total': 0,
        'concluidos': 0,
        'cancelados_faltas': 0,
        'abandonos': 0,
        'em_atendimento': 0,
        'pendentes': 0,
        'atrasos_abertura': 0
    }

    status_map = {
        'agendado': {'label': 'Agendado', 'badge': 'bg-primary text-white'},
        'confirmado': {'label': 'Confirmado', 'badge': 'bg-info text-dark'},
        'aguardando': {'label': 'Aguardando', 'badge': 'bg-warning text-dark'},
        'em_atendimento': {'label': 'Em Atendimento', 'badge': 'bg-primary text-white'},
        'em_andamento': {'label': 'Em Atendimento', 'badge': 'bg-primary text-white'},
        'concluido': {'label': 'Concluído',
                      'badge': 'bg-secondary-subtle text-secondary border border-secondary-subtle'},
        'finalizado': {'label': 'Finalizado',
                       'badge': 'bg-secondary-subtle text-secondary border border-secondary-subtle'},
        'cancelado': {'label': 'Cancelado', 'badge': 'bg-danger text-white'},
        'falta': {'label': 'Falta', 'badge': 'bg-dark text-white'},
        'ausente_pendente': {'label': 'Ausente', 'badge': 'bg-dark text-white'},
        'pendente': {'label': 'Pendente', 'badge': 'bg-warning text-dark'},
    }

    TOLERANCIA_MINUTOS = 5

    for item in todos_agendamentos:
        raw_status = getattr(item, 'status', None)
        status_key_orig = raw_status.value if hasattr(raw_status, 'value') else raw_status
        st = str(status_key_orig).lower().strip() if status_key_orig is not None else ''

        cliente_obj = getattr(item, 'cliente', None)
        beneficiario_obj = getattr(item, 'beneficiario', None)

        # 🟢 RESOLUÇÃO BLINDADA DOS UUIDS CHAR(36) NA FONTE
        cliente_uuid_real = None
        if cliente_obj:
            cliente_uuid_real = getattr(cliente_obj, 'id', None) or getattr(cliente_obj, 'uuid', None)
            if cliente_uuid_real:
                cliente_uuid_real = str(cliente_uuid_real).strip()

        beneficiario_uuid_real = None
        if beneficiario_obj:
            beneficiario_uuid_real = getattr(beneficiario_obj, 'id', None) or getattr(beneficiario_obj, 'uuid', None)
            if beneficiario_uuid_real:
                beneficiario_uuid_real = str(beneficiario_uuid_real).strip()

        tipo_origem_ag = str(getattr(item, 'tipo_origem', '') or '').strip().lower()
        eh_avulso = (tipo_origem_ag in {'avulso', 'manual'} and not cliente_uuid_real)
        info_fila_avulso = (
            mapa_fila_por_agendamento.get(int(item.id))
            if (eh_avulso and getattr(item, 'id', None) is not None)
            else None
        )
        nome_fila_avulso = info_fila_avulso.get('nome') if info_fila_avulso else None

        nome_cliente = "Cliente Avulso"
        if cliente_obj:
            nome_cliente = (
                    getattr(cliente_obj, 'nome', None) or
                    getattr(cliente_obj, 'razao_social', None) or
                    "Cliente Avulso"
            )
        elif nome_fila_avulso:
            nome_cliente = nome_fila_avulso

        tem_beneficiario = beneficiario_obj is not None
        nome_beneficiario = getattr(beneficiario_obj, 'nome', '') if tem_beneficiario else ''
        tipo_persona = getattr(beneficiario_obj, 'tipo_persona', 'humano') if tem_beneficiario else 'humano'

        foto_beneficiario_url = beneficiario_obj.url_foto if (
                tem_beneficiario and hasattr(beneficiario_obj, 'url_foto')) else ''

        nome_exibicao = nome_beneficiario if (tem_beneficiario and nome_beneficiario) else nome_cliente

        # Resolução da foto do atendido
        foto_atendido_url = None
        if cliente_obj:
            try:
                cliente_id_str = cliente_uuid_real
                if cliente_id_str:
                    cliente_cadastro = ModCadastroCliente.query.filter_by(id=cliente_id_str).first()
                    if cliente_cadastro and cliente_cadastro.status_conta == 'ativo' and cliente_cadastro.cpf_hash:
                        vinculo_agenda = ModVinculoModulo.obter_vinculo_cliente(
                            modulo_slug='agenda',
                            cpf_hash=cliente_cadastro.cpf_hash,
                            email=cliente_cadastro.email
                        )
                        if vinculo_agenda and vinculo_agenda.url_foto_perfil:
                            foto_atendido_url = vinculo_agenda.url_foto_perfil
                        else:
                            v_por_cpf = ModVinculoModulo.query.filter_by(
                                modulo_slug='agenda',
                                cpf_hash=cliente_cadastro.cpf_hash,
                                ativo=True
                            ).first()
                            if v_por_cpf and v_por_cpf.url_foto_perfil:
                                foto_atendido_url = v_por_cpf.url_foto_perfil
            except Exception as e:
                print(f"⚠️ [DASHBOARD FOTO] Erro ao resolver foto via ModVinculoModulo: {e}")

        if not foto_atendido_url:
            raw_foto_atendido = None
            if beneficiario_obj:
                raw_foto_atendido = (
                        getattr(beneficiario_obj, 'foto_url', None) or
                        getattr(beneficiario_obj, 'foto', None) or
                        getattr(beneficiario_obj, 'avatar', None)
                )

            if not raw_foto_atendido and cliente_obj:
                raw_foto_atendido = (
                        getattr(cliente_obj, 'foto_url', None) or
                        getattr(cliente_obj, 'foto', None) or
                        getattr(cliente_obj, 'avatar', None)
                )

            foto_atendido_url = get_avatar_url(raw_foto_atendido) if raw_foto_atendido else None

        inicial_atendido = nome_exibicao[0].upper() if nome_exibicao else 'C'

        whatsapp_cliente = None
        if cliente_obj:
            whatsapp_cliente = (
                    getattr(cliente_obj, 'whatsapp', None) or
                    getattr(cliente_obj, 'celular', None) or
                    getattr(cliente_obj, 'telefone', None)
            )
        elif info_fila_avulso and info_fila_avulso.get('whatsapp'):
            whatsapp_cliente = info_fila_avulso.get('whatsapp')

        if getattr(item, 'itens', None) and len(item.itens) > 0:
            itens_ordenados = sorted(item.itens, key=lambda x: getattr(x, 'ordem_execucao', 1))

            cursor_horario = item.data_hora_inicio
            inicio_item_anterior = item.data_hora_inicio

            for sub_index, it in enumerate(itens_ordenados):
                prof_item_id_raw = it.colaborador_id_contrato or getattr(it, 'profissional_id', None)
                if not prof_item_id_raw:
                    continue

                prof_item_id_str = str(prof_item_id_raw).strip().lower()

                if prof_ids_permitidos_str and prof_item_id_str not in prof_ids_permitidos_str:
                    duracao_servico = getattr(it.servico, 'duracao_em_minutos', 30) if getattr(it, 'servico',
                                                                                               None) else 30
                    modo = getattr(it, 'modo_execucao', 'sequencial')

                    if modo == 'sequencial':
                        inicio_item_anterior = cursor_horario
                        cursor_horario = cursor_horario + timedelta(minutes=duracao_servico)
                    continue

                prof_obj = it.profissional
                prof_item_nome = (
                        getattr(it, 'nome_profissional', None) or
                        getattr(prof_obj, 'nome', None) or
                        getattr(getattr(prof_obj, 'usuario', None), 'nome', None) or
                        'Profissional'
                )

                raw_foto_prof = None
                if prof_obj:
                    raw_foto_prof = (
                            getattr(prof_obj, 'url_foto_profissional', None) or
                            getattr(prof_obj, 'foto_url', None) or
                            getattr(prof_obj, 'url_foto', None) or
                            getattr(prof_obj, 'foto', None) or
                            getattr(getattr(prof_obj, 'usuario', None), 'url_foto_perfil', None)
                    )
                prof_foto_url = get_avatar_url(raw_foto_prof) if raw_foto_prof else None

                duracao_servico = getattr(it.servico, 'duracao_em_minutos', 30) if getattr(it, 'servico', None) else 30
                modo = getattr(it, 'modo_execucao', 'sequencial')

                if modo == 'simultaneo' and sub_index > 0:
                    inicio_item_dt = inicio_item_anterior
                    fim_item_dt = inicio_item_dt + timedelta(minutes=duracao_servico)
                else:
                    inicio_item_dt = cursor_horario
                    fim_item_dt = inicio_item_dt + timedelta(minutes=duracao_servico)
                    inicio_item_anterior = inicio_item_dt
                    cursor_horario = fim_item_dt

                item_status = getattr(it, 'status_item', getattr(it, 'status', None))
                raw_item_st = item_status.value if hasattr(item_status, 'value') else item_status

                effective_st = str(raw_item_st).lower().strip() if raw_item_st is not None else (
                    st if st else 'pendente')

                raw_dt_inicio_real = getattr(it, 'data_hora_inicio_real', None)
                inicio_real_fmt = '--:--'
                if raw_dt_inicio_real:
                    if hasattr(raw_dt_inicio_real, 'strftime'):
                        inicio_real_fmt = raw_dt_inicio_real.strftime('%H:%M')
                    else:
                        str_dt = str(raw_dt_inicio_real)
                        inicio_real_fmt = str_dt.split(' ')[1][:5] if ' ' in str_dt else str_dt[:5]

                metricas_hoje['total'] += 1

                if effective_st in ['concluido', 'finalizado']:
                    metricas_hoje['concluidos'] += 1
                elif effective_st in ['cancelado', 'falta']:
                    metricas_hoje['cancelados_faltas'] += 1
                    if effective_st == 'falta':
                        metricas_hoje['abandonos'] += 1
                elif effective_st == 'ausente_pendente':
                    metricas_hoje['cancelados_faltas'] += 1
                    metricas_hoje['abandonos'] += 1
                elif effective_st in ['em_atendimento', 'em_andamento']:
                    metricas_hoje['em_atendimento'] += 1
                    metricas_hoje['pendentes'] += 1
                else:
                    metricas_hoje['pendentes'] += 1

                limite_inicio_item = inicio_item_dt + timedelta(minutes=TOLERANCIA_MINUTOS)
                esta_atrasado_item = (
                        data_filtro == hoje and
                        effective_st in ['agendado', 'confirmado', 'aguardando', 'pendente', 'ausente_pendente'] and
                        agora_tz > limite_inicio_item
                )

                if esta_atrasado_item:
                    metricas_hoje['atrasos_abertura'] += 1

                info_status = deepcopy(
                    status_map.get(effective_st, {'label': effective_st.capitalize(), 'badge': 'bg-secondary'})
                )
                if esta_atrasado_item:
                    info_status['label'] = 'Atrasado'
                    info_status['badge'] = 'bg-danger text-white'

                nome_servico = getattr(it.servico, 'nome', 'Serviço Geral') if getattr(it, 'servico',
                                                                                       None) else 'Serviço Geral'
                val_un = getattr(it, 'preco_unitario', None)
                valor_fmt = f"R$ {val_un:,.2f}".replace('.', ',') if val_un is not None else "R$ 0,00"

                agendamentos_ocupados.append({
                    'tipo': 'ocupado',
                    'id': f"{item.id}_{it.id}",
                    'agendamento_id': item.id,
                    'item_id': it.id,
                    'status': effective_st,

                    'prof_obj': prof_obj,
                    'profissional_id': prof_item_id_str,
                    'colaborador_id': prof_item_id_str,

                    'profissional_nome': prof_item_nome,
                    'nome_profissional': prof_item_nome,
                    'colaborador_nome': prof_item_nome,

                    'foto_profissional': prof_foto_url,
                    'profissional_foto': prof_foto_url,
                    'colaborador_foto': prof_foto_url,

                    'inicio_dt': inicio_item_dt,
                    'fim_dt': fim_item_dt,
                    'fim_bloqueio_dt': fim_item_dt,
                    'hora_inicio': inicio_item_dt.strftime('%H:%M'),
                    'hora_fim': fim_item_dt.strftime('%H:%M'),
                    'inicio_real_fmt': inicio_real_fmt,
                    'data_hora_inicio_real': raw_dt_inicio_real,

                    'cliente_nome': nome_cliente,
                    'eh_avulso': eh_avulso,
                    'classe_card_avulso': 'card-agendamento-avulso border-warning bg-warning-subtle' if eh_avulso else '',
                    'foto_atendido': foto_atendido_url,
                    'inicial_cliente': inicial_atendido,
                    'cliente_telefone': whatsapp_cliente,

                    # 🟢 INJEÇÃO EXPLÍCITA DOS UUIDS CHAR(36) LEGÍTIMOS
                    'cliente_id': cliente_uuid_real,
                    'beneficiario_id': beneficiario_uuid_real if tem_beneficiario else '',

                    'tem_beneficiario': tem_beneficiario,
                    'nome_beneficiario': nome_beneficiario,
                    'tipo_persona': tipo_persona,
                    'foto_beneficiario': foto_beneficiario_url,

                    'servico_nome': nome_servico,
                    'valor_formatado': valor_fmt,
                    'valor_total': valor_fmt,
                    'status_slug': 'atrasado' if esta_atrasado_item else effective_st,
                    'status_label': info_status['label'],
                    'status_badge_class': info_status['badge'],
                    'esta_atrasado': esta_atrasado_item,
                    'modo_execucao': modo,
                    'ordem_execucao': getattr(it, 'ordem_execucao', sub_index + 1),
                    'observacoes': getattr(item, 'observacoes', '') or getattr(item, 'observacao',
                                                                               '') or 'Nenhuma observação.'
                })

    # =========================================================================
    # 🎯 6. CONSTRUÇÃO DA GRADE OPERACIONAL
    # =========================================================================
    grade_completa = []
    hora_atual_dt = datetime.combine(data_filtro, time(8, 0))
    limite_padrao_dt = datetime.combine(data_filtro, time(21, 0))

    if agendamentos_ocupados:
        maior_fim_agendamento = max(ag['fim_bloqueio_dt'] for ag in agendamentos_ocupados)
        hora_limite_dt = max(limite_padrao_dt, maior_fim_agendamento)
    else:
        hora_limite_dt = limite_padrao_dt

    agendamentos_ocupados.sort(key=lambda x: x['inicio_dt'])

    while hora_atual_dt < hora_limite_dt:
        ags_no_horario = [ag for ag in agendamentos_ocupados if
                          ag['inicio_dt'] <= hora_atual_dt < ag['fim_bloqueio_dt']]

        if ags_no_horario:
            for ag in ags_no_horario:
                grade_completa.append(ag)
            hora_atual_dt = max(ag['fim_bloqueio_dt'] for ag in ags_no_horario)
        else:
            proximos = [ag for ag in agendamentos_ocupados if ag['inicio_dt'] > hora_atual_dt]
            fim_slot_livre = hora_atual_dt + timedelta(minutes=tempo_minimo_empresa)

            if proximos and proximos[0]['inicio_dt'] < fim_slot_livre:
                fim_slot_livre = proximos[0]['inicio_dt']

            if fim_slot_livre > hora_limite_dt:
                fim_slot_livre = hora_limite_dt

            if hora_atual_dt < fim_slot_livre:
                grade_completa.append({
                    'tipo': 'livre',
                    'hora_inicio': hora_atual_dt.strftime('%H:%M'),
                    'hora_fim': fim_slot_livre.strftime('%H:%M'),
                    'profissional_id': str(prof_id_param) if prof_id_param else ''
                })

            hora_atual_dt = fim_slot_livre

    # =========================================================================
    # 🎯 7. PROFISSIONAIS ATIVOS E NOTIFICAÇÕES
    # =========================================================================
    profissionais_ativos = []

    if pode_gerenciar:
        profissionais_ativos = ColaboradorContrato.query.options(
            joinedload(ColaboradorContrato.cadastro_modulo),
            joinedload(ColaboradorContrato.usuario)
        ).filter_by(
            id_local=empresa_id,
            status_profissional='ativo'
        ).all()

    usuario_uuid_lower = usuario_uuid.strip().lower()
    notificacoes_empresa = []
    total_notificacoes_nao_lidas = 0

    try:
        base_query_notif = AghNotificacao.query.filter(
            func.lower(AghNotificacao.destinatario_id) == usuario_uuid_lower,
            AghNotificacao.lida == False,
            or_(
                AghNotificacao.empresa_id == empresa_id,
                AghNotificacao.empresa_id.is_(None)
            )
        )
        total_notificacoes_nao_lidas = base_query_notif.count()
        notificacoes_empresa = base_query_notif.order_by(AghNotificacao.criado_em.desc()).limit(10).all()
    except Exception as e:
        print(f"[DEBUG DASHBOARD EMPRESA] Erro ao buscar notificações: {e}")

    # =========================================================================
    # 🎯 8. RETORNO PARA O TEMPLATE
    # =========================================================================
    return render_template(
        'agenda/dashboard_empresa.html',
        empresa=empresa,
        empresa_id=empresa_id,
        empresa_logo_url=empresa_logo_url,
        data_filtro=data_filtro,
        prof_id_param=prof_id_param,
        tempo_minimo_empresa=tempo_minimo_empresa,
        fila_operacional=fila_operacional,
        metricas_hoje=metricas_hoje,
        slots_grade=grade_completa,
        grade_completa=grade_completa,
        profissionais_ativos=profissionais_ativos,
        total_notificacoes_nao_lidas=total_notificacoes_nao_lidas,
        notificacoes=notificacoes_empresa,
        agora_tz=agora_tz,
        hora_atual_str=agora_tz.strftime('%H:%M'),
        servicos=servicos_oferecidos,
        servicos_oferecidos=servicos_oferecidos,
        profissionais=profissionais_ativos if pode_gerenciar else (
            [contrato_colaborador] if contrato_colaborador else []),
        pode_gerenciar=pode_gerenciar,
        e_colaborador=e_colaborador,
        colaboradorcontrato=contrato_colaborador,
        contrato_usuario=contrato_colaborador,
        hoje=hoje
    )


def _calcular_duracao_total(rascunho=None, agendamento_original=None, dados=None, args=None):
    # INICIALIZAÇÃO OBRIGATÓRIA NA LINHA 1 DA FUNÇÃO
    servico_ids = []

    if dados:
        raw_servicos = dados.get('servico_ids') or dados.get('servicos') or dados.get('servico_id')
        if raw_servicos:
            if isinstance(raw_servicos, str):
                servico_ids = [int(x.strip()) for x in raw_servicos.split(',') if x.strip().isdigit()]
            elif isinstance(raw_servicos, (list, set, tuple)):
                servico_ids = [int(x) for x in raw_servicos if str(x).isdigit()]
            elif isinstance(raw_servicos, int):
                servico_ids = [raw_servicos]

    if not servico_ids and rascunho and getattr(rascunho, 'itens', None):
        servico_ids = [item.servico_id for item in rascunho.itens if getattr(item, 'servico_id', None)]

    if not servico_ids and agendamento_original and getattr(agendamento_original, 'itens', None):
        servico_ids = [item.servico_id for item in agendamento_original.itens if getattr(item, 'servico_id', None)]

    if not servico_ids and args:
        raw_args = args.get('servico_ids') or args.get('servicos') or args.get('servico_id')
        if raw_args:
            servico_ids = [int(x.strip()) for x in str(raw_args).split(',') if x.strip().isdigit()]

    if not servico_ids:
        return 0

    servicos_db = AghServico.query.filter(AghServico.id.in_(servico_ids)).all()

    duracao_total = sum(
        getattr(s, 'duracao_minutos_int', 0) or getattr(s, 'duracao_minutos', 0) or 0
        for s in servicos_db
    )

    return duracao_total if duracao_total > 0 else 30


@agenda_bp.route('/', methods=['GET'])
@agenda_bp.route('', methods=['GET'])
def index_agenda():
    """
    📌 PORTA DE ENTRADA DO MÓDULO AGENDA
    Qualquer chamada para /agenda ou /agenda/ cai aqui.
    """
    # 1. Se NÃO estiver autenticado no módulo Agenda, manda DIRETO para o login/identificação do módulo
    if not session.get('autenticado_modulo_agenda'):
        # Limpa resíduos por segurança
        session.pop('autenticado_modulo_agenda', None)

        # Redireciona direto para a tela inicial de Auth da Agenda
        return redirect(url_for('auth.login', modulo='agenda'))

    # 2. Se JÁ ESTIVER autenticado no módulo, vai direto para o Painel/Dashboard
    return redirect(url_for('agenda.dashboard_cliente'))


@agenda_bp.route('/desafiar-senha/<int:cliente_id>', methods=['GET', 'POST'])
def desafiar_senha(cliente_id):
    """
    DESAFIO DE SENHA: Segunda etapa do login para quem já é cliente do módulo.
    Valida a senha e, se correta, inicializa a sessão e abre o Dashboard.
    """
    # 1. BUSCA O CLIENTE NO BANCO DA AGENDA
    cliente = ModCadastroCliente.query.get_or_404(cliente_id)

    # Se o cliente já estiver logado com essa mesma conta, manda direto pro painel
    if session.get('cliente_modulo_id') == cliente.id:
        return redirect(url_for('agenda.dashboard_cliente'))

    if request.method == 'POST':
        senha_digitada = request.form.get('senha_login', '')

        if not senha_digitada:
            flash("Por favor, digite sua senha.", "warning")
            return render_template('agenda/desafiar_senha.html', cliente=cliente)

        # 2. VALIDAÇÃO DA SENHA (HASH SEGURO)
        # Substitua por 'cliente.senha == senha_digitada' APENAS se ainda estiver em texto puro para testes
        if cliente and check_password_hash(cliente.senha, senha_digitada):

            # 3. ESTABELECIMENTO DA SESSÃO ISOLADA
            session['cliente_modulo_id'] = cliente.id
            session['usuario_nome'] = cliente.nome  # Mantém o nome acessível se necessário

            flash(f"Olá, {cliente.nome}! Acesso autorizado.", "success")

            # 4. DIRECIONAMENTO PARA O DASHBOARD QUE REVISAMOS
            return redirect(url_for('agenda.dashboard_cliente'))

        else:
            flash("Senha incorreta. Por favor, tente novamente.", "danger")

    # Se for GET, renderiza a tela passando o objeto cliente (para exibir o nome/foto dele se quiser)
    return render_template('agenda/desafiar_senha.html', cliente=cliente)

def gerar_username_unico(nome_completo):
    """
    Gera um username amigável (nome.sobrenome) baseado no nome completo.
    Se houver duplicidade na tabela mod_cadastro_cliente, adiciona um sufixo numérico.
    """
    nome_limpo = utils.limpar_string(nome_completo)
    partes = nome_limpo.split()

    # Define a base do username
    if len(partes) >= 2:
        username_base = f"{partes[0]}.{partes[1]}"
    elif len(partes) == 1:
        username_base = partes[0]
    else:
        username_base = "cliente"

    username_proposto = username_base
    contador = 1

    # Loop infinito seguro: só para quando encontra um username vago no banco
    while True:
        usuario_existente = ModCadastroCliente.query.filter_by(username_modulo=username_proposto).first()
        if not usuario_existente:
            return username_proposto

        # Se o username já existir, adiciona o número atual e incrementa para a próxima tentativa
        username_proposto = f"{username_base}{contador}"
        contador += 1


def gerar_token_cadastro(cpf):
    """Gera o token assinado usando a SECRET_KEY do app."""
    serializador = URLSafeTimedSerializer(current_app.config["SECRET_KEY"])
    return serializador.dumps(cpf, salt="ativacao-modulo-cliente")


@agenda_bp.route('/balcao/cadastrar', methods=['GET', 'POST'])
def cadastro_balcao():
    form = FormCadastroBalcao()

    if form.validate_on_submit():
        username_automatico = gerar_username_unico(form.nome.data)
        senha_temporaria = str(secrets.randbelow(900000) + 100000)
        senha_hash = bcrypt.generate_password_hash(senha_temporaria).decode('utf-8')

        # Converte a string "dd/mm/aaaa" vinda do formulário para um objeto Date do Python
        try:
            data_convertida = datetime.strptime(form.data_nascimento.data, '%d/%m/%Y').date()
        except ValueError:
            flash("Formato de data inválido. Use dd/mm/aaaa.", "danger")
            return render_template('agenda/cadastro_balcao.html', form=form)

        novo_cliente = ModCadastroCliente(
            nome=form.nome.data,
            cpf=form.cpf.data,
            whatsapp=form.whatsapp.data,
            email=form.email.data,
            data_nascimento=data_convertida,  # Grava o objeto correto no banco
            username_modulo=username_automatico,
            senha_modulo_hash=senha_hash
        )

        try:
            db.session.add(novo_cliente)
            db.session.commit()

            # --- PREPARAÇÃO PARA O DISPARO (WHATSAPP / EMAIL) ---
            # Aqui deixamos printado no log do Flask as credenciais que seriam enviadas.
            # Em poucos dias, conectaremos a API de disparo aqui usando esses dados.
            print("\n" + "=" * 50)
            print(f"CLIENTE CADASTRADO NO BALCÃO COM SUCESSO!")
            print(f"Nome: {novo_cliente.nome}")
            print(f"Username Gerado: {username_automatico}")
            print(f"Senha Temporária: {senha_temporaria}")
            print(f"Disparar para WhatsApp: {novo_cliente.whatsapp}")
            print(f"Disparar para E-mail: {novo_cliente.email}")
            print("=" * 50 + "\n")

            flash(f"Cliente {novo_cliente.nome} cadastrado! Usuário: {username_automatico} | Senha: {senha_temporaria}",
                  "success")
            return redirect(url_for('agenda.cadastro_balcao'))

        except Exception as e:
            db.session.rollback()
            flash("Erro crítico ao salvar o cliente no banco de dados paralelo.", "danger")
            # Loga o erro real no seu arquivo feedin.log automaticamente
            from flask import current_app
            current_app.logger.error(f"Erro no cadastro de balcão: {str(e)}")

    return render_template('agenda/cadastro_balcao.html', form=form)


from flask import render_template, request, g, redirect, url_for, flash
from feedin.middlewares import requer_acesso_modulo, resolver_contexto_usuario, requer_nivel
from feedin.modules.agenda import agenda_bp
from feedin.modules.empresa.models import ColaboradorContrato, EseEmpresa


@agenda_bp.route('/<int:empresa_id>/painel-gerencial', methods=['GET'], endpoint='painel_agenda')
@login_required
def painel_agenda(empresa_id=None):
    if not empresa_id:
        empresa_id = request.args.get('empresa_id', type=int)

    if not empresa_id:
        flash("Estabelecimento não especificado.", "warning")
        return redirect(url_for('dashboard'))

    ese_empresa = EseEmpresa.query.get_or_404(empresa_id)
    agora_utc = datetime.now(timezone.utc)

    # 1. Leitura estrita da tabela de módulos (A Fonte da Verdade)
    modulo_agenda = ModEmpresaModulo.query.filter_by(
        empresa_id=ese_empresa.id,
        modulo_slug='agenda'
    ).first()

    total_profissionais = ColaboradorContrato.query.filter_by(
        id_local=ese_empresa.id,
        status_profissional='ativo',
        data_desligamento=None
    ).count()

    limite_profissionais = modulo_agenda.limite_profissionais if modulo_agenda else 3
    limite_clientes = modulo_agenda.limite_clientes if modulo_agenda else 12
    tipo_plano = modulo_agenda.tipo_plano if modulo_agenda else 'degustacao'
    data_vencimento = modulo_agenda.data_vencimento if modulo_agenda else None

    # Tratativa segura para a data de vencimento
    dias_restantes = 'Vitalício/Ilimitado'
    if data_vencimento:
        if data_vencimento.tzinfo is None:
            data_vencimento = data_vencimento.replace(tzinfo=timezone.utc)
        dias_restantes = (data_vencimento - agora_utc).days

    # 2. Checklist de Prontidão
    tem_servicos = EseServicoOferecido.query.filter_by(
        empresa_id=ese_empresa.id
    ).count() > 0

    horarios_empresa = EseHorarioFuncionamento.query.filter(
        EseHorarioFuncionamento.empresa_id == ese_empresa.id,
        EseHorarioFuncionamento.horario_abertura.isnot(None),
        EseHorarioFuncionamento.horario_fechamento.isnot(None)
    ).all()

    tem_horarios = len(horarios_empresa) > 0

    # Mapa de janelas da empresa por dia_semana: {dia_semana: [(abertura, fechamento), ...]}
    faixas_por_dia = {}
    for h in horarios_empresa:
        faixas_por_dia.setdefault(h.dia_semana, []).append(
            (h.horario_abertura, h.horario_fechamento)
        )

    # Busca contratos ativos com escala ativa e ao menos uma habilidade/serviço vinculado
    candidatos_profissionais = (
        db.session.query(ColaboradorContrato, EscalaTrabalhoColaborador)
        .join(
            EscalaTrabalhoColaborador,
            EscalaTrabalhoColaborador.contrato_id == ColaboradorContrato.id
        )
        .join(
            EseColaboradorServicoHabilidade,
            EseColaboradorServicoHabilidade.contrato_id == ColaboradorContrato.id
        )
        .filter(
            ColaboradorContrato.id_local == ese_empresa.id,
            ColaboradorContrato.status_profissional == 'ativo',
            ColaboradorContrato.data_desligamento.is_(None),
            EscalaTrabalhoColaborador.ativo.is_(True)
        )
        .all()
    )

    tem_profissionais_configurados = False
    for _contrato, escala in candidatos_profissionais:
        # Se houver janela definida na escala, valida se está contida na grade da empresa
        if escala.inicio_expediente and escala.fim_expediente:
            if escala.dia_semana is not None:
                faixas_dia = faixas_por_dia.get(escala.dia_semana, [])
                dentro_do_expediente = any(
                    abertura <= escala.inicio_expediente and escala.fim_expediente <= fechamento
                    for abertura, fechamento in faixas_dia
                )
                if not dentro_do_expediente:
                    continue
            tem_profissionais_configurados = True
            break

    servicos_oferecidos = EseServicoOferecido.query.filter_by(empresa_id=empresa_id).all()

    tem_servicos_com_preco = False
    for srv in servicos_oferecidos:
        preco_registro = EseServicoPreco.query.filter_by(
            empresa_id=empresa_id,
            taxonomia_id=srv.taxonomia_id
        ).first()

        valor_preco = 0.0
        if preco_registro and preco_registro.novo_valor is not None:
            try:
                raw_val = preco_registro.novo_valor
                valor_preco = float(str(raw_val).replace(',', '.').strip())
            except (ValueError, TypeError):
                valor_preco = 0.0

        if valor_preco > 0:
            tem_servicos_com_preco = True
            break

    checklist = [
        {
            "item": "Cadastro de Serviços e Preços",
            "atendido": tem_servicos,
            "detalhe": "Necessário para os clientes escolherem o atendimento."
        },
        {
            "item": "Vínculo de Profissionais na Equipe",
            "atendido": tem_profissionais_configurados,
            "detalhe": "Exige escala dentro do expediente da empresa e serviços habilitados."
        },
        {
            "item": "Expediente e Horários de Atendimento",
            "atendido": tem_horarios,
            "detalhe": "Grade de funcionamento do estabelecimento configurada."
        }
    ]

    pronto_para_uso = all(c['atendido'] for c in checklist)

    link_publico = url_for('agenda.dashboard_empresa', empresa_id=ese_empresa.id,
                           _external=True) if pronto_para_uso else ""

    return render_template(
        'agenda/painel_agenda.html',
        empresa=ese_empresa,
        empresa_id=empresa_id,
        modulo=modulo_agenda,
        tipo_plano=tipo_plano,
        data_vencimento=data_vencimento,
        dias_restantes=dias_restantes,
        total_profissionais=total_profissionais,
        limite_profissionais=limite_profissionais,
        limite_clientes=limite_clientes,
        checklist=checklist,
        pronto_para_uso=pronto_para_uso,
        link_publico=link_publico
    )


# Rota para o Empreendedor reverter a perda de prazo do cliente (Exceção à regra)
@agenda_bp.route('/reagendamento/reverter/<int:id>')
def reverter_prazo(id):
    """Permite ao empreendedor reverter a perda de prazo de um cliente (Exceção)."""
    agendamento = AghAgendamento.query.get_or_404(id)
    agendamento.status = 'reagendamento_pendente'
    agendamento.data_solicitacao_reagendamento = datetime.now()
    db.session.commit()
    flash(f"Prazo do cliente {agendamento.cliente.nome} revertido com sucesso!", "success")
    return redirect(url_for('agenda.painel_agenda'))


@agenda_bp.route('/servicos', methods=['GET', 'POST'])
def gerenciar_servicos():
    form = FormServico()

    # Substitua pelo ID do usuário logado quando o login manager estiver integrado ao módulo
    estabelecimento_id_atual = 1

    if form.validate_on_submit():
        novo_servico = AghServico(
            estabelecimento_id=estabelecimento_id_atual,
            nome=form.nome.data,
            preco=form.preco.data,
            duracao_minutos=form.duracao_minutos.data,
            descricao=form.descricao.data,
            exibir_descricao_pwa=form.exibir_descricao_pwa.data
        )

        db.session.add(novo_servico)
        db.session.commit()
        flash(f"Serviço '{novo_servico.nome}' cadastrado com sucesso!", "success")
        return redirect(url_for('agenda.gerenciar_servicos'))

    # Busca todos os serviços já cadastrados por esse estabelecimento para listar na tela
    servicos_cadastrados = AghServico.query.filter_by(
        estabelecimento_id=estabelecimento_id_atual,
        is_ativo=True
    ).order_by(AghServico.nome.asc()).all()

    return render_template(
        'agenda/gerenciar_servicos.html',
        form=form,
        servicos=servicos_cadastrados
    )

@agenda_bp.route('/empresas/<int:empresa_id>/favoritar', methods=['POST'])
@login_required
def toggle_favorito_empresa(empresa_id):
    usuario_logado_id = current_user.id
    empresa = EseEmpresa.query.get_or_404(empresa_id)

    favorito_existente = UsuarioFavorito.query.filter_by(
        usuario_id=usuario_logado_id,
        empresa_id=empresa.id
    ).first()

    if favorito_existente:
        db.session.delete(favorito_existente)
        db.session.commit()
        return jsonify({
            "sucesso": True,          # <--- Note que o JS lê 'sucesso'
            "eh_favorita": False,      # <--- Note que o JS lê 'eh_favorita'
            "mensagem": "Removido dos favoritos"
        }), 200

    novo_favorito = UsuarioFavorito(
        usuario_id=usuario_logado_id,
        empresa_id=empresa.id
    )
    db.session.add(novo_favorito)
    db.session.commit()

    return jsonify({
        "sucesso": True,          # <--- Note que o JS lê 'sucesso'
        "eh_favorita": True,       # <--- Note que o JS lê 'eh_favorita'
        "mensagem": "Adicionado aos favoritos com sucesso!"
    }), 200


def _subquery_agenda_ativa(agora_utc=None):
    agora = agora_utc or datetime.now(timezone.utc)
    filtros = [
        ModEmpresaModulo.empresa_id == EseEmpresa.id,
        ModEmpresaModulo.ativo == True,
        or_(
            ModEmpresaModulo.data_vencimento.is_(None),
            ModEmpresaModulo.data_vencimento >= agora
        )
    ]
    if hasattr(ModEmpresaModulo, 'modulo_slug'):
        filtros.append(ModEmpresaModulo.modulo_slug == 'agenda')
    elif hasattr(ModEmpresaModulo, 'modulo'):
        filtros.append(ModEmpresaModulo.modulo == 'agenda')

    return db.session.query(ModEmpresaModulo.id).filter(*filtros).correlate(EseEmpresa).exists()


@agenda_bp.route('/negocios')
def home_negocios():
    """Renderiza a central de atendimento urbana (Listagem de Empresas)"""

    # 🪐 1. VALIDAÇÃO DE CONTEXTO EXCLUSIVA DA AGENDA
    if 'cliente_modulo_id' not in session:
        # Se ele não tem o cliente_modulo_id na sessão, mas já está logado no app,
        # ele não deveria ir pro Auth de novo, e sim para a seleção de perfil/cliente da Agenda!
        # Se a única forma de pegar essa ID é no login, mandamos para o Auth com aviso claro:
        flash("Por favor, selecione seu perfil para acessar a Agenda.", "warning")
        return redirect(url_for('auth.login', next_url=url_for('agenda.home_negocios')))

    # =========================================================================
    # 🏙️ 2. CONTEXTO OPERACIONAL ATIVO (Usuário autenticado na Agenda)
    # =========================================================================
    # Garante os estados padrão de navegação na sessão da Agenda
    if 'modo_visao' not in session:
        session['modo_visao'] = 'cliente'
    if 'nivel_acesso_atual' not in session:
        session['nivel_acesso_atual'] = 10

    cliente_id = session.get('cliente_modulo_id')
    cliente_operacional = ModCadastroCliente.query.get(cliente_id)

    # Prevenção caso o registro tenha sido deletado do banco manualmente
    if not cliente_operacional:
        session.pop('cliente_modulo_id', None)
        return redirect(url_for('auth.login', next_url='/agenda/negocios'))

    # 🏢 LÓGICA DE NEGÓCIOS: Busca as empresas locais
    empresas_locais = []  # Sua lógica de busca de locais ativos vai aqui

    # =========================================================================
    # 🎨 3. ENTREGA DA RENDERIZAÇÃO FINAL
    # =========================================================================
    return render_template(
        'agenda/home_negocios.html',
        cliente=cliente_operacional,
        empresas=empresas_locais,
        cidade="Piracicaba",
        estado="SP",
        favoritos=[],
        notificacoes=[]
    )


@agenda_bp.route('/logout')
def logout():
    """
    🚪 LOGOUT INTEGRADO E ADAPTATIVO
    Limpa o estado de login do Flask-Login (Core) e destrói
    completamente as credenciais e contextos de módulos da sessão.
    """
    if current_user.is_authenticated:
        logout_user()

    # Destrói chaves comerciais, IDs de módulos e limpa vestígios de sessões passadas
    chaves_para_remover = [
        'cliente_modulo_id',
        'usuario_id',
        'modulo_slug_atual',
        'empresa_id_atual',
        'local_id_atual',
        'empresa_ativa_id',
        'next_url',
        'temp_cadastro_email',
        'temp_cadastro_senha',
        'navegacao_via_hub'
    ]
    for chave in chaves_para_remover:
        session.pop(chave, None)

    flash("Você saiu do sistema com segurança.", "info")
    # 2. REDIRECIONAMENTO DIRETO E SEMPRE PARA O AUTH DO MÓDULO
    return redirect(url_for('auth.login', modulo='agenda'))


@agenda_bp.route('/balcao/sair')
@login_required
def sair_modo_balcao():
    """
    📌 DESATIVA MODO OPERACIONAL (BALCÃO)
    Desativa o modo interno do lojista (funcionário/gerente)
    e o devolve pacificamente para a visão urbana como cliente.
    """
    # 1. Limpa o contexto operacional de balcão da sessão
    session.pop('modo_visao', None)
    session.pop('nivel_acesso_atual', None)
    session.pop('papel_nome', None)
    session.pop('cargo_institucional', None)

    # 2. Resgata e limpa o ID do local onde ele estava operando
    id_local_atual = session.pop('local_contexto_id', None)

    flash("Você saiu do modo interno e retornou para a visão da cidade.", "info")

    # 3. Decisão inteligente de destino pós-saída
    if id_local_atual:
        return redirect(url_for('agenda.detalhe_empresa', empresa_id=id_local_atual))

    return redirect(url_for('agenda.home_negocios'))


@agenda_bp.route('/api/busca-autocomplete')
def busca_autocomplete():
    """Retorna empresas para o input inteligente do JS baseado no modelo EseEmpresa"""
    termo = request.args.get('q', '').strip()

    if not termo or len(termo) < 2:
        return jsonify([])  # Protege o SQLite de buscas pesadas com 1 letra

    # Buscando na tabela EseEmpresa criada hoje cedo na Fase 1
    # Filtra por nome ou categoria trazendo apenas os 8 primeiros para manter o PWA ágil
    resultados = EseEmpresa.query.filter(
        (EseEmpresa.nome.ilike(f'%{termo}%')) |
        (EseEmpresa.categoria.ilike(f'%{termo}%'))
    ).limit(8).all()

    # Formatação do JSON respeitando os campos que você mapeou na Fase 1
    sugestoes = []
    for empresa in resultados:
        sugestoes.append({
            'id': empresa.id,
            'nome': empresa.nome,
            'categoria': empresa.categoria,
            'slug': empresa.slug,  # ex: 'salao-do-ze' para navegação direta
            'logomarca': empresa.logomarca or '/static/img/default-logo.png'
        })

    return jsonify(sugestoes)


@agenda_bp.route('/gerencial/marca', methods=['GET', 'POST'])
def gerenciar_marca():
    """Painel do Empreendedor: Customização de Identidade Visual e Cores"""
    estabelecimento_id_atual = 1
    empresa = EseEmpresa.query.get_or_404(estabelecimento_id_atual)

    form = FormConfigMarca(obj=empresa)  # Já pré-carrega os dados existentes no banco

    if form.validate_on_submit():
        empresa.nome = form.nome.data
        empresa.categoria = form.categoria.data
        empresa.cor_primaria = form.cor_primaria.data
        empresa.cor_secundaria = form.cor_secundaria.data

        db.session.commit()
        flash("Identidade de marca atualizada com sucesso!", "success")
        return redirect(url_for('agenda.gerenciar_marca'))

    return render_template('agenda/gerenciar_marca.html', form=form, empresa=empresa)


@agenda_bp.route('/gerencial/equipe', methods=['GET', 'POST'])
def gerenciar_equipe():
  """Painel do Empreendedor: Cadastro e Listagem de Colaboradores"""
  estabelecimento_id_atual = 1
  form = FormColaborador()

  if form.validate_on_submit():
    # 1. Recupera o id_cargo do form ou usa um ID padrão (ex: 1 para Operador/Geral)
    id_cargo = getattr(form, 'id_cargo', None)
    id_cargo_val = (
        id_cargo.data if id_cargo and id_cargo.data else 1
    )  # Fallback para ID do cargo

    # 2. Instancia o contrato usando os campos reais do model ColaboradorContrato
    novo_contrato = ColaboradorContrato(
        id_local=estabelecimento_id_atual,
        id_cadastro_cliente=form.id_cadastro_cliente.data,  # UUID (36 chars) do ModCadastroCliente
        id_cargo=id_cargo_val,
        # Expediente padrão inicial (8h às 18h) caso não venha no form
        hora_inicio_expediente=getattr(
            form, 'hora_inicio_expediente', None
        ).data
        if hasattr(form, 'hora_inicio_expediente')
        and form.hora_inicio_expediente.data
        else time(8, 0),
        hora_fim_expediente=getattr(form, 'hora_fim_expediente', None).data
        if hasattr(form, 'hora_fim_expediente') and form.hora_fim_expediente.data
        else time(18, 0),
        status_profissional='ativo',
    )

    db.session.add(novo_contrato)
    db.session.commit()

    # Utiliza a property @property def nome do model (que acessa cadastro_modulo.nome)
    flash(
        f"Colaborador '{novo_contrato.nome}' adicionado à equipe com sucesso!",
        'success',
    )
    return redirect(url_for('agenda.gerenciar_equipe'))

  # 3. Busca a equipe ativa utilizando o relacionamento 'cadastro_modulo' (ModCadastroCliente)
  equipe = (
      ColaboradorContrato.query.filter_by(
          id_local=estabelecimento_id_atual, status_profissional='ativo'
      )
      .join(ColaboradorContrato.cadastro_modulo)
      .order_by(ModCadastroCliente.nome.asc())
      .all()
  )

  return render_template(
      'agenda/gerenciar_equipe.html', form=form, equipe=equipe
  )


@agenda_bp.route('/balcao/credenciamento', methods=['GET', 'POST'])
@login_required
def credenciamento_balcao():
    """
    📌 CREDENCIAMENTO E ESTRUTURAÇÃO DE NOVO ESTABELECIMENTO/EMPRESA
    Permite ao empreendedor registrar seu ponto físico (Local) e a empresa comercial.
    """
    empreendedor_id = current_user.id
    form = FormCredenciamentoLocal()

    if form.validate_on_submit():
        id_existente = form.id_local_existente.data

        try:
            # 1. TRATATIVA DO PONTO FÍSICO (LOCAL)
            if id_existente:
                local = Local.query.get(id_existente)
                if not local:
                    flash("Ponto físico selecionado inválido.", "danger")
                    return redirect(url_for('agenda.credenciamento_balcao'))
            else:
                local = Local()
                local.data_cadastro = datetime.now(timezone.utc)
                db.session.add(local)

            # População dos dados físicos do Local
            local.nome = form.nome_ponto_fisico.data.strip() if hasattr(form, 'nome_ponto_fisico') else form.nome.data.strip()
            local.documento = form.documento.data.strip() if form.documento.data else None
            local.cep = form.cep.data.strip()
            local.logradouro = form.logradouro.data.strip()
            local.numero = form.numero.data.strip()
            local.bairro = form.bairro.data.strip()
            local.cidade = form.cidade.data.strip()
            local.estado = form.estado.data.upper() if form.estado.data else 'SP'
            local.telefone = form.telefone.data.strip() if hasattr(form, 'telefone') and form.telefone.data else None
            local.is_whatsapp = form.is_whatsapp.data if hasattr(form, 'is_whatsapp') else False

            local.id_empreendedor = empreendedor_id  # Dono do "Prédio"
            local.esta_ativo = True
            local.status_operacional = 'ativo'

            # Gravação do histórico de ocupação
            ocupacao = HistoricoOcupacaoLocal(
                local=local,
                id_empreendedor=empreendedor_id,
                plano_contratado='pro'  # <--- Alterado de 'degustacao' para 'pro'
            )
            db.session.add(ocupacao)

            # Flush para gerar o ID do local
            db.session.flush()

            # 2. TRATATIVA DA EMPRESA (O INQUILINO DA AGENDA)
            nova_empresa = EseEmpresa(
                proprietario_id=empreendedor_id,
                local_id=local.id,
                nome=form.nome.data.strip(),
                categoria=form.categoria.data.strip() if hasattr(form, 'categoria') and form.categoria.data else "Geral",
                slug=form.slug.data.strip() if hasattr(form, 'slug') and form.slug.data else f"empresa-{local.id}"
            )
            db.session.add(nova_empresa)
            db.session.flush()

            # 3. VÍNCULO AUTOMÁTICO COM O MÓDULO 'AGENDA' (MODO PRO / SEM DEGUSTAÇÃO)
            modulo_agenda = ModEmpresaModulo(
                empresa_id=nova_empresa.id,
                modulo_slug='agenda',
                ativo=True,
                status_homologacao='homologado',
                tipo_plano='pro',  # <--- Alterado de 'degustacao' para 'pro'
                termo_aceito=True,
                data_aceite=datetime.now(timezone.utc)
            )
            db.session.add(modulo_agenda)

            # Gravação atômica de todas as entidades
            db.session.commit()

            flash("Estabelecimento e Empresa estruturados com sucesso no FeedIn!", "success")
            return redirect(url_for('agenda.dashboard_cliente'))

        except Exception as e:
            db.session.rollback()
            print(f"Erro crítico no credenciamento: {e}")
            flash("Ocorreu um erro interno ao processar o credenciamento.", "danger")

    return render_template('agenda/credenciamento.html', form=form)


@agenda_bp.route('/empresa/<int:empresa_id>')
def detalhe_empresa(empresa_id):
    """
    📌 PERFIL PÚBLICO E VITRINE DO ESTABELECIMENTO (HUB PWA)
    """
    from datetime import datetime, date, timedelta
    from sqlalchemy import or_
    from sqlalchemy.orm import joinedload
    from feedin.utils import calcular_status_funcionamento

    # 1. Busca empresa
    empresa = EseEmpresa.query.options(
        joinedload(EseEmpresa.categoria_rel),
        joinedload(EseEmpresa.local_fisico)
    ).get_or_404(empresa_id)

    # -------------------------------------------------------------------------
    # 2. PERMISSÕES, STATUS E COMANDA ABERTA DO USUÁRIO LOGADO
    # -------------------------------------------------------------------------
    exibir_switch_operacional = False
    is_colaborador = False
    nivel_neste_local = "Cliente"
    eh_favorita = False
    beneficiarios = []

    # Comanda / Cobrança e Itens Consumidos (Preservados)
    cobranca_ativa = None
    itens_comanda = []
    total_comanda = 0.0
    total_consumacao = 0.0

    # Comanda / Consumação dos Colaboradores estruturada para o template
    consumacao_agrupada = {
        'pedidos_equipe': [],
        'total_geral': 0.0
    }

    cliente = None
    url_foto_titular = None

    if current_user.is_authenticated:
        user_uuid = str(current_user.id)
        cliente = ModCadastroCliente.query.get(user_uuid)

        if cliente:
            # 🎯 BUSCA O VÍNCULO COMPOSTO NO MÓDULO 'agenda'
            vinculo = ModVinculoModulo.obter_vinculo_cliente(
                modulo_slug='agenda',
                cpf_hash=cliente.cpf_hash,
                email=cliente.email
            )

            if vinculo:
                url_foto_titular = vinculo.url_foto_perfil

        # 1. Checa favorito
        eh_favorita = UsuarioFavorito.query.filter_by(
            usuario_id=user_uuid,
            empresa_id=empresa_id
        ).first() is not None

        # 2. Checa se é proprietário
        proprietario_id = str(
            getattr(empresa, 'proprietario_id', None) or getattr(empresa, 'usuario_proprietario_id', ''))
        eh_proprietario = (proprietario_id == user_uuid)

        # 3. Busca contrato ativo no local
        contrato_ativo = ColaboradorContrato.query.filter_by(
            id_local=empresa.id,
            id_cadastro_cliente=user_uuid,
            status_profissional='ativo'
        ).first()

        # Define se é colaborador/gestor ativo
        is_colaborador = (contrato_ativo is not None) or eh_proprietario

        # 4. Libera switch operacional se for proprietário ou colaborador
        if eh_proprietario or contrato_ativo:
            exibir_switch_operacional = True
            nivel_neste_local = "Gestor" if (eh_proprietario or (
                    contrato_ativo and getattr(contrato_ativo, 'nivel_acesso', 0) >= 666)) else "Operacional"

        # 5. Busca dependentes/beneficiários vinculados ao titular
        beneficiarios = ClienteBeneficiario.query.filter_by(
            cliente_id=user_uuid,
            ativo=True
        ).order_by(ClienteBeneficiario.nome.asc()).all()

        # 6. Busca a Cobrança ABERTA vinculada ao cliente nesta empresa
        cobranca_ativa = Cobranca.query.filter(
            Cobranca.cliente_id == user_uuid,
            Cobranca.empresa_id == empresa_id,
            Cobranca.status.in_(['PENDENTE', 'ABERTA', 'EM_ANDAMENTO'])
        ).order_by(Cobranca.data_emissao.desc()).first()

        if cobranca_ativa:
            itens_comanda = PdvComandaItem.query.filter_by(cobranca_id=cobranca_ativa.id).all()
            pedidos_equipe = []

            for item in itens_comanda:
                v_unit = float(getattr(item, 'preco_unitario', 0.0) or 0.0)
                qtd = int(getattr(item, 'quantidade', 1) or 1)
                v_tot = float(getattr(item, 'valor_total', 0.0) or (qtd * v_unit))

                # Tenta resgatar nome do produto no model do item ou do relacionamento
                nome_produto = getattr(item, 'nome_produto', None) or getattr(item, 'descricao', None)
                if not nome_produto and hasattr(item, 'produto_rel') and item.produto_rel:
                    nome_produto = getattr(item.produto_rel, 'nome', getattr(item.produto_rel, 'descricao', 'Produto'))

                pedidos_equipe.append({
                    'id': item.id,
                    'nome': nome_produto or 'Produto',
                    'quantidade': qtd,
                    'valor_unitario': v_unit,
                    'valor_total': v_tot
                })

            total_comanda = sum(p['valor_total'] for p in pedidos_equipe)
            total_consumacao = total_comanda

            consumacao_agrupada = {
                'pedidos_equipe': pedidos_equipe,
                'total_geral': total_comanda
            }

    # -------------------------------------------------------------------------
    # REGRA DE TRIAGEM DE DEPENDENTES
    # -------------------------------------------------------------------------
    requer_triagem_dependente = (
            getattr(empresa, 'requer_triagem_dependente', False) or
            getattr(getattr(empresa, 'categoria_rel', None), 'exige_beneficiario', False)
    )

    # -------------------------------------------------------------------------
    # 3. ABA 1: SERVIÇOS E PREÇOS VIGENTES
    # -------------------------------------------------------------------------
    precos_query = EseServicoPreco.query.filter(
        EseServicoPreco.empresa_id == empresa.id,
        EseServicoPreco.novo_valor > 0
    ).all()
    mapa_precos = {p.taxonomia_id: float(p.novo_valor) for p in precos_query}

    servicos_brutos = EseServicoOferecido.query.options(
        joinedload(EseServicoOferecido.servico_taxonomia)
    ).filter_by(empresa_id=empresa.id).all()

    servicos = []
    for s in servicos_brutos:
        if s.taxonomia_id in mapa_precos:
            s.preco_vigente = mapa_precos[s.taxonomia_id]
            servicos.append(s)

    # -------------------------------------------------------------------------
    # 4. ABA 2: HORÁRIOS E GRADE COMERCIAL
    # -------------------------------------------------------------------------
    status_func = calcular_status_funcionamento(empresa.id)
    status_hoje = status_func

    horarios_bd = EseHorarioFuncionamento.query.filter_by(
        empresa_id=empresa.id
    ).order_by(EseHorarioFuncionamento.dia_semana.asc(), EseHorarioFuncionamento.periodo_id.asc()).all()

    dias_semana_map = [
        (0, 'Segunda-feira'), (1, 'Terça-feira'), (2, 'Quarta-feira'),
        (3, 'Quinta-feira'), (4, 'Sexta-feira'), (5, 'Sábado'), (6, 'Domingo')
    ]

    hoje_bd = datetime.now().weekday()

    grade_semanal = []
    for dia_idx, nome_dia in dias_semana_map:
        turnos_dia = [h for h in horarios_bd if h.dia_semana == dia_idx]
        grade_semanal.append({
            'dia_num': dia_idx,
            'nome_dia': nome_dia,
            'eh_hoje': (dia_idx == hoje_bd),
            'turnos': turnos_dia
        })

    data_hoje = date.today()
    excecoes_proximas = EmpresaCalendarioExcecao.query.options(
        joinedload(EmpresaCalendarioExcecao.feriado_oficial)
    ).filter(
        EmpresaCalendarioExcecao.empresa_id == empresa.id,
        EmpresaCalendarioExcecao.data_excecao >= data_hoje,
        EmpresaCalendarioExcecao.data_excecao <= (data_hoje + timedelta(days=180)),
        EmpresaCalendarioExcecao.trabalha_no_dia == False
    ).order_by(EmpresaCalendarioExcecao.data_excecao.asc()).all()

    # -------------------------------------------------------------------------
    # 5. ABA 3: EQUIPE DE PROFISSIONAIS
    # -------------------------------------------------------------------------
    colaboradores_contratos = ColaboradorContrato.query.options(
        joinedload(ColaboradorContrato.cargo),
        joinedload(ColaboradorContrato.cadastro_modulo)
    ).filter(
        ColaboradorContrato.id_local == empresa.id,
        ColaboradorContrato.status_profissional == 'ativo',
        ColaboradorContrato.data_desligamento.is_(None)
    ).all()

    colaboradores = []
    for contrato in colaboradores_contratos:
        cad = contrato.cadastro_modulo
        nome_exibicao = contrato.nome
        username_exibicao = getattr(cad, 'username_modulo', None) or getattr(cad, 'username', None) if cad else None
        cargo_exibicao = contrato.cargo.nome_cargo if getattr(contrato, 'cargo', None) and hasattr(contrato.cargo,
                                                                                                   'nome_cargo') else getattr(
            getattr(contrato, 'cargo', None), 'nome', getattr(contrato, 'papel_nome', 'Especialista'))

        foto_raw = getattr(contrato, 'foto_profissional', None) or \
                   (getattr(cad, 'foto_url', None) if cad else None) or \
                   (getattr(cad, 'foto', None) if cad else None)

        url_foto = None
        if foto_raw:
            foto_raw = str(foto_raw).strip()
            if foto_raw.lower() not in ['none', 'null', '']:
                if foto_raw.startswith(('http://', 'https://')):
                    url_foto = foto_raw
                else:
                    caminho_limpo = foto_raw.replace('\\', '/')
                    if 'uploads/' in caminho_limpo.lower():
                        idx = caminho_limpo.lower().find('uploads/')
                        caminho_relativo = caminho_limpo[idx + 8:]
                    else:
                        caminho_relativo = caminho_limpo.lstrip('/')
                    url_foto = url_for('empresa.static', filename=f'uploads/{caminho_relativo}')

        colaboradores.append({
            'id': contrato.id,
            'id_cadastro_cliente': contrato.id_cadastro_cliente,
            'nome': nome_exibicao,
            'username': username_exibicao,
            'cargo_nome': cargo_exibicao,
            'foto_raw': foto_raw,
            'url_foto': url_foto,
            'data_contratacao': contrato.data_contratacao,
            'escala_vigente': contrato.escala_vigente,
            'excecoes_ativas': contrato.excecoes_ativas
        })

    # -------------------------------------------------------------------------
    # 6. RENDERIZAÇÃO DA VIEW
    # -------------------------------------------------------------------------
    return render_template(
        'agenda/detalhe_empresa.html',
        empresa=empresa,
        cliente=cliente,
        url_foto_titular=url_foto_titular,
        servicos=servicos,
        grade_semanal=grade_semanal,
        excecoes_proximas=excecoes_proximas,
        colaboradores=colaboradores,
        is_colaborador=is_colaborador,
        nivel_neste_local=nivel_neste_local,
        status_func=status_func,
        status_funcionamento=status_func,
        eh_favorita=eh_favorita,
        exibir_switch_operacional=exibir_switch_operacional,
        beneficiarios=beneficiarios,
        requer_triagem_dependente=requer_triagem_dependente,
        status_hoje=status_hoje,
        cobranca_ativa=cobranca_ativa,
        itens_comanda=itens_comanda,
        total_comanda=total_comanda,
        total_consumacao=total_consumacao,
        consumacao_agrupada=consumacao_agrupada
    )

@agenda_bp.route('/empresa/<int:empresa_id>/entrar-balcao')
def entrar_modo_balcao(empresa_id):
    """
    Gatilho acionado pelo botão físico. Altera o estado da sessão
    e ativa o ecossistema administrativo.
    """
    usuario_id_teste = 1
    usuario_logado = Usuario.query.get(usuario_id_teste)
    empresa = EseEmpresa.query.get_or_404(empresa_id)

    # Validação de segurança baseada na nossa matriz de níveis
    # Para entrar no balcão, precisa ter nível de funcionário ou dono (>= 300, conforme sua tabela)
    # Aqui verificamos o nível contextual dele nesta empresa
    is_autorizado = False
    nivel_atribuido = 10

    if empresa.proprietario_id == usuario_logado.id and usuario_logado.nivel_acesso == 999:
        is_autorizado = True
        nivel_atribuido = 999
    else:
        vinculo = ColaboradorContrato.query.filter_by(
            id_local=empresa.id, id_usuario=usuario_logado.id, status_profissional='ativo'
        ).first()
        if vinculo and vinculo.nivel_acesso >= 300:  # Ex: De assistente para cima
            is_autorizado = True
            nivel_atribuido = vinculo.nivel_acesso

    if not is_autorizado:
        flash("Seu nível de acesso atual não permite gerenciar este estabelecimento.", "danger")
        return redirect(url_for('agenda.detalhe_empresa', empresa_id=empresa_id))

    # Grava o contexto na sessão do Flask
    session['modo_visao'] = 'balcao'
    session['empresa_ativa_id'] = empresa.id
    session['nivel_acesso_atual'] = nivel_atribuido
    session['usuario_is_pioneiro'] = usuario_logado.is_pioneiro  # Carrega a flag global de Pioneiro

    # Redireciona para o painel gerencial que você já tem funcional
    return redirect(url_for('agenda.painel_agenda'))


@agenda_bp.route('/identificar', methods=['GET', 'POST'])
def identificar_usuario():
    if request.method == 'GET':
        return redirect(url_for('auth.login', next_url=request.url))

    email_digitado = request.form.get('email_login', '').strip().lower()

    if not email_digitado:
        flash("Por favor, informe seu E-mail para continuar.", "warning")
        return redirect(url_for('agenda.identificar_usuario'))

    # Limpamos resíduos antigos da agenda na sessão para garantir uma entrada limpa
    session.pop('cliente_modulo_id', None)
    session.pop('modo_visao', None)

    # 🔍 CAMADA 1: O usuário já é um cliente cadastrado no universo da Agenda?
    cliente_oficial = ModCadastroCliente.query.filter_by(email=email_digitado).first()
    if cliente_oficial:
        return redirect(url_for('agenda.desafiar_senha', cliente_id=cliente_oficial.id))

    # 🔍 CAMADA 2: O e-mail está na Fila de Ativação do Balcão da Agenda (Limbo)?
    cliente_fila = ModFilaAtivacaoCliente.query.filter_by(email=email_digitado).first()
    if cliente_fila:
        flash("Seu cadastro foi iniciado no balcão! Por favor, acesse o link enviado para criar sua senha de acesso.",
              "info")
        return redirect(url_for('agenda.identificar_usuario'))

    # 🔍 CAMADA 3: Não está na Agenda, mas possui conta no Core? (Atrelo Silencioso)
    # Buscamos APENAS a entidade básica para capturar o ID e fazer o vínculo
    usuario_core = Usuario.query.filter_by(email=email_digitado).first()

    if usuario_core:
        # Criamos o registro na tabela de Clientes da Agenda isolando as informações necessárias
        # Se o campo de nome no seu Core for diferente, o próprio script captura dinamicamente aqui
        nome_usuario = getattr(usuario_core, 'nome', getattr(usuario_core, 'nome_completo', 'Usuário Central'))

        # Geramos um username exclusivo para a operação deste módulo
        username_novo = gerar_username_unico(nome_usuario)

        novo_cliente = ModCadastroCliente(
            usuario_id=usuario_core.id,  # O único elo real com o Core guardado aqui
            nome=nome_usuario,
            email=usuario_core.email,
            username_modulo=username_novo,
            # Se existirem dados de CPF no core, replica de forma estática sem herança viva
            cpf_hash=usuario_core.identidade_civil.cpf_hash if getattr(usuario_core, 'identidade_civil', None) else None,
            cpf_criptografado=usuario_core.identidade_civil.cpf_criptografado if getattr(usuario_core, 'identidade_civil', None) else None
        )

        db.session.add(novo_cliente)
        db.session.commit()

        flash("Identificamos seu perfil urbano! Defina uma senha para acessar o painel de serviços.", "success")
        return redirect(url_for('agenda.definir_senha_nova', cliente_id=novo_cliente.id))

    # 🔍 CAMADA 4: E-mail totalmente novo (Cadastro Orgânico na Agenda)
    return redirect(url_for('agenda.cadastro_organico_novo', email_inicial=email_digitado))


@agenda_bp.route('/agenda/autenticar/sucesso')
def redireciona_por_perfil():
    """
    Controlador central de tráfego pós-login.
    Garante que cada perfil caia exatamente no seu ambiente de direito.
    """
    # Resgata o nível contextualizado na sessão
    nivel = session.get('nivel_acesso_atual', 10)  # 10 = Cidadão Padrão
    modo_visao = session.get('modo_visao', 'cliente')

    # Perfil 1: O Dono da Empresa/Empreendedor Supremo (999)
    if nivel == 999:
        # Se ele escolheu o Modo Balcão, vai para o gerenciamento interno
        if modo_visao == 'balcao':
            return redirect(url_for('agenda.painel_agenda'))
        # Se ele quer apenas navegar, vai para a home de negócios tradicional
        return redirect(url_for('agenda.home_negocios'))

    # Perfil 2: Corpo Técnico/Colaboradores Operacionais (De 666 a 888)
    elif nivel >= 666:
        # Funcionários caem direto no cockpit de atendimento para trabalhar
        session['modo_visao'] = 'balcao'
        return redirect(url_for('agenda.painel_agenda'))

    # Perfil 3: O Cidadão/Consumidor Comum (Nível 10)
    else:
        session['modo_visao'] = 'cliente'
        # Cai direto na tela de agendamentos dele (Meus Horários) ou na vitrine de Piracicaba
        return redirect(url_for('agenda.home_negocios'))


@agenda_bp.route('/habilitar-cliente', methods=['GET', 'POST'])
def habilitar_cliente_no_modulo():
    proximo_passo = request.args.get('next_url', '') or request.form.get('next_url', '')
    form = FormHabilitarModulo()

    if form.validate_on_submit():
        cpf_digitado = re.sub(r'\D', '', form.cpf.data)
        email_modulo = form.email.data.strip().lower()
        senha_modulo = form.senha.data
        nome_modulo = form.nome.data.strip()
        whatsapp_modulo = form.whatsapp.data.strip()

        try:
            hash_civil = IdentidadeCivil.gerar_hash(cpf_digitado)
            identidade_core = IdentidadeCivil.query.filter_by(cpf_hash=hash_civil).first()
            usuario_id_capturado = identidade_core.usuario_id if identidade_core else None

            cliente_existente = ModCadastroCliente.query.filter_by(email=email_modulo).first()
            if cliente_existente:
                flash("Este e-mail já está ativo. Prossiga com seu login.", "info")
                return redirect(url_for('auth.login', next_url=proximo_passo))

            novo_cliente = ModCadastroCliente(
                usuario_id=usuario_id_capturado,
                nome=nome_modulo,
                email=email_modulo,
                whatsapp=whatsapp_modulo,
                username_modulo=email_modulo,
                senha_hash=generate_password_hash(senha_modulo),
                status_conta='ativo'
            )
            novo_cliente.cpf = cpf_digitado

            db.session.add(novo_cliente)
            ModFilaAtivacaoCliente.query.filter_by(email=email_modulo).delete()
            db.session.commit()

            # Alimenta o contexto da sessão local
            session['cliente_modulo_id'] = novo_cliente.id
            session['usuario_id'] = novo_cliente.usuario_id
            session['modo_visao'] = 'cliente'
            session['nivel_acesso_atual'] = 10

            flash("Sua conta foi habilitada com sucesso!", "success")

            # =========================================================================
            # 🛡️ INTEGRAÇÃO COM A ESTEIRA AUTÔNOMA DE IDENTIDADE
            # =========================================================================
            # Se o usuário criado NÃO veio atrelado a um ID do Core (ou seja, usuário_id é None)
            # ou se ele não passou pela validação da LGPD ainda, nós barramos aqui e empurramos
            # para a tela autônoma de validação que criamos no Auth.

            if not usuario_id_capturado or (current_user.is_authenticated and not current_user.aceite_lgpd):
                # Guarda o destino final para onde ele queria ir após se validar
                destino_apos_validacao = proximo_passo or url_for('agenda.home_negocios')

                # Desvia o fluxo para a tela centralizada do Auth
                return redirect(url_for('auth.validar_identidade_tela', next_url=destino_apos_validacao))
            # =========================================================================

            if proximo_passo:
                return redirect(proximo_passo)
            return redirect(url_for('agenda.home_negocios'))

        except Exception as e:
            db.session.rollback()
            print(f"🚨 Erro Crítico no Auth Universal: {e}")
            flash("Houve um erro técnico ao ativar seu acesso.", "danger")

    return render_template('auth/validar_identidade.html', form=form, next_url=proximo_passo)


@agenda_bp.route('/<string:slug_empresa>/balcao/gerar-fila', methods=['POST'])
@login_required
@requer_acesso_modulo('agenda')
def gerar_fila_ativacao(slug_empresa: str):
    empresa = EseEmpresa.query.filter_by(slug=slug_empresa).first_or_404()
    nome = (request.form.get('nome') or '').strip()
    cpf_limpo = re.sub(r'\D', '', request.form.get('cpf') or '')
    whatsapp = (request.form.get('whatsapp') or '').strip()
    email = (request.form.get('email') or '').strip().lower()

    if not nome or not cpf_limpo:
        flash("❌ Nome e CPF são obrigatórios para gerar o link de ativação.", "danger")
        return redirect(url_for('agenda.painel_agenda'))

    usuario_existente = Usuario.query.filter_by(cpf=cpf_limpo).first()
    agora = datetime.now(timezone.utc)
    tempo_limite = agora + timedelta(hours=24)
    token = gerar_token_cadastro(cpf_limpo)

    novo_limbo = ModFilaAtivacaoCliente(
        usuario_id=usuario_existente.id if usuario_existente else None,
        nome=nome,
        cpf=cpf_limpo,
        whatsapp=whatsapp or None,
        email=email or None,
        token=token,
        data_disparo=agora,
        data_expiracao=tempo_limite,
        data_tentativa_abertura=None
    )

    db.session.add(novo_limbo)
    db.session.commit()

    link_final = url_for('agenda.concluir_via_link', token=token, _external=True)
    # TODO: disparar envio de link_final via WhatsApp quando o conector estiver ativo

    flash("✅ Agendamento fixado. Link temporário de ativação gerado na fila (válido por 24h).", "success")
    return redirect(url_for('agenda.painel_agenda'))


@agenda_bp.route('/concluir-ativacao/<token>', methods=['GET', 'POST'])
def concluir_via_link(token):
    registro_fila = ModFilaAtivacaoCliente.query.filter_by(token=token).first_or_404()

    agora = datetime.now(timezone.utc)
    expiracao = registro_fila.data_expiracao
    if expiracao and expiracao.tzinfo is None:
        expiracao = expiracao.replace(tzinfo=timezone.utc)

    if expiracao and agora > expiracao:
        flash("⏳ Este link de ativação expirou (prazo de 24h). Solicite um novo link no atendimento.", "warning")
        return render_template('cadastro/conclusao_modulo.html', fila=registro_fila, expirado=True)

    if registro_fila.data_tentativa_abertura is None:
        registro_fila.data_tentativa_abertura = agora
        db.session.commit()

    id_local_atual = session.get('local_contexto_id')

    if request.method == 'POST':
        email_obrigatorio = request.form.get('email', '').strip().lower()
        data_nascimento_raw = request.form.get('data_nascimento')
        senha_digitada = request.form.get('password')

        if not senha_digitada:
            flash("A definição de uma senha é obrigatória para acessar seu painel.", "danger")
            return render_template('cadastro/conclusao_modulo.html', fila=registro_fila)

        cpf_hash_procurado, cpf_limpo = utils.preparar_e_hashear_cpf(registro_fila.cpf)
        identidade_core = IdentidadeCivil.query.filter_by(cpf_hash=cpf_hash_procurado).first()
        usuario_id_core = identidade_core.usuario_id if identidade_core else None

        if usuario_id_core and id_local_atual:
            try:
                epoca_atual = Epoca.query.filter_by(eh_vigente=True).first()
                if not epoca_atual:
                    epoca_atual = Epoca.query.filter(Epoca.nome_exibicao.like('%(Atual)%')).first()

                vinculo_existente = VinculoUsuarioLocal.query.filter_by(
                    usuario_id=usuario_id_core,
                    local_id=id_local_atual
                ).first()

                if not vinculo_existente:
                    novo_vinculo = VinculoUsuarioLocal(
                        usuario_id=usuario_id_core,
                        local_id=id_local_atual,
                        experiencia=f"Ativado via Módulo Agenda na época {epoca_atual.nome_exibicao if epoca_atual else 'Vigente'}"
                    )
                    db.session.add(novo_vinculo)

                if epoca_atual:
                    historico_existente = UsuarioLocalEpoca.query.filter_by(
                        id_usuario=usuario_id_core,
                        id_local=id_local_atual,
                        id_epoca=epoca_atual.id
                    ).first()

                    if not historico_existente:
                        novo_historico = UsuarioLocalEpoca(
                            id_usuario=usuario_id_core,
                            id_local=id_local_atual,
                            id_epoca=epoca_atual.id
                        )
                        db.session.add(novo_historico)

            except Exception as e:
                current_app.logger.error(f"⚠️ Erro silencioso ao processar memória social no onboarding: {str(e)}")

        try:
            from feedin import bcrypt

            senha_hasheada_modulo = bcrypt.generate_password_hash(senha_digitada).decode('utf-8')
            username_gerado = (
                email_obrigatorio.split('@')[0]
                if email_obrigatorio
                else f"user_{int(datetime.now().timestamp())}"
            )

            novo_cliente = ModCadastroCliente(
                usuario_id=usuario_id_core,
                nome=registro_fila.nome,
                whatsapp=registro_fila.whatsapp,
                email=email_obrigatorio if email_obrigatorio else None,
                data_nascimento=datetime.strptime(data_nascimento_raw, '%Y-%m-%d').date() if data_nascimento_raw else None,
                username_modulo=username_gerado,
                senha_modulo_hash=senha_hasheada_modulo
            )
            novo_cliente.cpf = cpf_limpo

            db.session.add(novo_cliente)
            db.session.delete(registro_fila)
            db.session.commit()

            flash("Seu acesso de conveniência foi ativado com sucesso!", "success")
            return redirect(url_for('agenda.dashboard_cliente'))

        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"💥 ERRO CRÍTICO NA GRAVAÇÃO DO MÓDULO AGENDA: {str(e)}")
            flash("Houve um problema ao finalizar seu cadastro. Tente novamente.", "danger")
            return render_template('cadastro/conclusao_modulo.html', fila=registro_fila)

    return render_template('cadastro/conclusao_modulo.html', fila=registro_fila)

def _resolver_alocacao_sequencial_balcao(empresa_id, servicos_sel, data_inicio_proposta, profissional_preferencial_id=None):
    """
    Aloca cada serviço a um contrato ativo habilitado em EseColaboradorServicoHabilidade,
    avançando o cursor de horário de forma sequencial e buscando a próxima janela livre
    quando o horário inicial não comporta a sequência.
    """
    if not servicos_sel:
        return [], data_inicio_proposta

    # Mapeia servico_oferecido_id -> lista de contratos ativos habilitados
    habilidades = EseColaboradorServicoHabilidade.query.filter(
        EseColaboradorServicoHabilidade.servico_oferecido_id.in_([s.id for s in servicos_sel])
    ).all()

    contratos_ativos = ColaboradorContrato.query.filter(
        ColaboradorContrato.id_local == empresa_id,
        ColaboradorContrato.status_profissional == 'ativo',
        ColaboradorContrato.data_desligamento.is_(None)
    ).all()
    mapa_contratos = {str(c.id): c for c in contratos_ativos}

    hab_por_servico = {}
    for h in habilidades:
        cid = str(h.contrato_id)
        if cid in mapa_contratos:
            hab_por_servico.setdefault(h.servico_oferecido_id, []).append(cid)

    # Busca agendamentos existentes no dia para checar conflito por colaborador
    inicio_dia = datetime.combine(data_inicio_proposta.date(), time.min)
    fim_dia = datetime.combine(data_inicio_proposta.date(), time.max)
    itens_dia = (
        AghAgendamentoItem.query.join(AghAgendamento)
        .filter(
            AghAgendamento.empresa_id == empresa_id,
            AghAgendamento.data_hora_inicio >= inicio_dia,
            AghAgendamento.data_hora_inicio <= fim_dia,
            AghAgendamento.status.notin_(['cancelado', 'falta'])
        )
        .all()
    )

    # Tenta a partir do horário proposto, avançando de 15 em 15 min até limite das 21h do dia
    cursor_tentativa = data_inicio_proposta
    limite_dia = datetime.combine(data_inicio_proposta.date(), time(21, 0))

    while cursor_tentativa < limite_dia:
        cursor_item = cursor_tentativa
        alocacoes = []
        viavel = True

        for idx, srv in enumerate(servicos_sel):
            dur_min = getattr(srv, 'duracao_em_minutos', None) or 60
            fim_item = cursor_item + timedelta(minutes=dur_min)

            candidatos = list(hab_por_servico.get(srv.id, []))
            # Prioriza o especialista escolhido se for o primeiro serviço ou se estiver habilitado
            if profissional_preferencial_id and str(profissional_preferencial_id) in candidatos:
                candidatos.remove(str(profissional_preferencial_id))
                candidatos.insert(0, str(profissional_preferencial_id))

            if not candidatos:
                # Fallback se a empresa não cadastrou habilidade explícita na tabela
                candidatos = [str(profissional_preferencial_id)] if profissional_preferencial_id else list(mapa_contratos.keys())

            escolhido_id = None
            for cid in candidatos:
                conflito = False
                for it in itens_dia:
                    it_cid = str(getattr(it, 'colaborador_id_contrato', '') or '')
                    if it_cid != cid:
                        continue
                    it_inicio = getattr(it, 'data_hora_inicio', None) or getattr(it.agendamento, 'data_hora_inicio', None)
                    it_fim = getattr(it, 'data_hora_fim', None) or getattr(it.agendamento, 'data_hora_fim', None)
                    if it_inicio and it_fim and (cursor_item < it_fim and fim_item > it_inicio):
                        conflito = True
                        break
                if not conflito:
                    escolhido_id = cid
                    break

            if not escolhido_id:
                viavel = False
                break

            alocacoes.append({
                'servico': srv,
                'colaborador_id_contrato': escolhido_id,
                'inicio_dt': cursor_item,
                'fim_dt': fim_item,
                'ordem_execucao': idx + 1
            })
            cursor_item = fim_item

        if viavel and alocacoes:
            return alocacoes, cursor_tentativa

        cursor_tentativa += timedelta(minutes=15)

    return [], data_inicio_proposta


# ROTA AUXILIAR API: Quando o usuário clica no autocomplete, trazemos os dados brutos do local para preenchimento automático
@agenda_bp.route('/api/local/<int:id_local>')
def api_obter_local(id_local):
    local = Local.query.get_or_404(id_local)
    return jsonify({
        'id': local.id,
        'nome': local.nome,
        'documento': local.documento or '',
        'cep': local.cep or '',
        'logradouro': local.logradouro or '',
        'numero': local.numero or '',
        'bairro': local.bairro or '',
        'cidade': local.cidade or 'Piracicaba',
        'estado': local.estado or 'SP',
        'telefone': local.telefone or '',
        'email': local.email or '',
        'id_categoria_principal': local.id_categoria_principal or ''
    })


def verificar_disponibilidade_agenda(id_local, id_profissional, data_inicio_proposta, duracao_minutos):
    """
    Analisa a grade horária e possíveis conflitos de um profissional.
    Retorna um dicionário com o diagnóstico: (status_sugerido, mensagem, id_substituto_alternativo)
    """
    # 1. Calcula o horário de término previsto para o serviço
    data_fim_proposta = data_inicio_proposta + timedelta(minutes=duracao_minutos)

    # Extrai apenas as frações de tempo (Time) para checar o expediente diário
    hora_inicio_proposta = data_inicio_proposta.time()
    hora_fim_proposta = data_fim_proposta.time()

    # 2. Busca o contrato de trabalho e expediente do profissional neste local
    contrato = ColaboradorContrato.query.filter_by(
        id_usuario=id_profissional,
        id_local=id_local,
        status_profissional='ativo'
    ).first()

    if not contrato:
        return {"valido": False, "status_sugerido": "erro",
                "msg": "Profissional não possui contrato ativo neste local."}

    # Converte os horários salvos como String/Text do banco para objetos de tempo (Time) do Python
    exp_inicio = datetime.strptime(contrato.hora_inicio_expediente, "%H:%M").time()
    exp_fim = datetime.strptime(contrato.hora_fim_expediente, "%H:%M").time()

    # 🚨 TESTE 1: Checa se a solicitação ESTOURA o limite do expediente (Sua regra de contingência!)
    if hora_inicio_proposta < exp_inicio or hora_fim_proposta > exp_fim:
        return {
            "valido": True,  # É válido para registro, mas sob condições especiais
            "status_sugerido": "sob_avaliacao_expediente",
            "msg": "O horário solicitado ultrapassa as barreiras do expediente normal do profissional.",
            "substituto_id": buscar_cadeira_substituta_livre(id_local, id_profissional, data_inicio_proposta,
                                                             data_fim_proposta, contrato.id_cargo)
        }

    # 🚨 TESTE 2: Checa se há choque direto com outro agendamento já confirmado na mesma janela (Double-Booking)
    conflito_direto = AghAgendamento.query.filter(
        AghAgendamento.id_profissional == id_profissional,
        AghAgendamento.id_local == id_local,
        AghAgendamento.status.in_(['confirmado', 'pendente', 'proposta_remanejamento']),
        AghAgendamento.data_hora_inicio < data_fim_proposta,
        AghAgendamento.data_hora_fim > data_inicio_proposta
    ).first()

    if conflito_direto:
        return {
            "valido": False,
            "status_sugerido": "conflito_agenda",
            "msg": "Este profissional já possui um atendimento agendado neste intervalo de tempo.",
            "substituto_id": buscar_cadeira_substituta_livre(id_local, id_profissional, data_inicio_proposta,
                                                             data_fim_proposta, contrato.id_cargo)
        }

    # Cenário Perfeito: Livre e dentro do horário
    return {"valido": True, "status_sugerido": "confirmado", "msg": "Horário disponível!", "substituto_id": None}


def buscar_cadeira_substituta_livre(id_local, id_profissional_atual, data_inicio, data_fim, id_cargo):
    """
    Procura em tempo real por outra cadeira (outro profissional com o mesmo cargo)
    que esteja livre e ativa no mesmo intervalo.
    """
    # Busca todos os outros colegas da mesma função/cargo no estabelecimento
    colegas = ColaboradorContrato.query.filter(
        ColaboradorContrato.id_local == id_local,
        ColaboradorContrato.id_cargo == id_cargo,
        ColaboradorContrato.id_usuario != id_profissional_atual,
        ColaboradorContrato.status_profissional == 'ativo'
    ).all()

    for colega in colegas:
        # Verifica se o expediente do colega cobre essa janela
        exp_inicio = datetime.strptime(colega.hora_inicio_expediente, "%H:%M").time()
        exp_fim = datetime.strptime(colega.hora_fim_expediente, "%H:%M").time()

        if data_inicio.time() >= exp_inicio and data_fim.time() <= exp_fim:
            # Checa se o colega está sem nenhum agendamento conflitante
            ocupado = AghAgendamento.query.filter(
                AghAgendamento.id_profissional == colega.id_usuario,
                AghAgendamento.id_local == id_local,
                AghAgendamento.status.in_(['confirmado', 'pendente', 'proposta_remanejamento']),
                AghAgendamento.data_hora_inicio < data_fim,
                AghAgendamento.data_hora_fim > data_inicio
            ).first()

            if not ocupado:
                return colega.id_usuario  # Retorna o ID do substituto ideal encontrado!

    return None  # Ninguém disponível na mesma função


def _montar_plano_atendimento_balcao(
    empresa_id: int,
    data_inicio: datetime,
    servicos_sel: list,
    duracao_fallback: int,
    preco_fallback: float,
    contrato_preferencial: ColaboradorContrato | None = None
):
    """
    Resolve especialista (contrato.id Integer) e janela de horário para cada serviço
    respeitando EseColaboradorServicoHabilidade e encadeando os serviços em sequência.
    Retorna (lista_itens_planejados, data_hora_fim_total, preco_total).
    """
    contratos_ativos = ColaboradorContrato.query.filter(
        ColaboradorContrato.id_local == empresa_id,
        ColaboradorContrato.status_profissional == 'ativo',
        ColaboradorContrato.data_desligamento.is_(None)
    ).all()

    mapa_contratos = {c.id: c for c in contratos_ativos if c.id is not None}

    if not servicos_sel:
        dur = duracao_fallback or 60
        contrato_escolhido = contrato_preferencial or (contratos_ativos[0] if contratos_ativos else None)
        if not contrato_escolhido:
            return [], data_inicio + timedelta(minutes=dur), float(preco_fallback or 0.0)
        return [{
            'servico': None,
            'servico_id': None,
            'contrato_id': int(contrato_escolhido.id),
            'ordem_execucao': 1,
            'inicio': data_inicio,
            'fim': data_inicio + timedelta(minutes=dur),
            'duracao_minutos': dur,
            'preco_unitario': float(preco_fallback or 0.0),
            'status_item': 'confirmado'
        }], data_inicio + timedelta(minutes=dur), float(preco_fallback or 0.0)

    cursor_inicio = data_inicio
    preco_total = 0.0
    itens_planejados = []

    for ordem_idx, srv in enumerate(servicos_sel, start=1):
        dur_item = int(getattr(srv, 'duracao_em_minutos', None) or duracao_fallback or 30)
        fim_item = cursor_inicio + timedelta(minutes=dur_item)
        preco_item = float(getattr(srv, 'preco', None) or 0.0)
        preco_total += preco_item

        # Contratos habilitados para este serviço específico na empresa
        habilidades_srv = EseColaboradorServicoHabilidade.query.filter_by(
            servico_oferecido_id=srv.id
        ).all()
        ids_habilitados = [
            int(h.contrato_id) for h in habilidades_srv
            if h.contrato_id is not None and int(h.contrato_id) in mapa_contratos
        ]

        # Se a tabela de habilidades não tiver vínculo cadastrado para o serviço, cai para contratos ativos
        candidatos_ids = list(ids_habilitados) if ids_habilitados else [int(c.id) for c in contratos_ativos]

        # Prioriza o profissional selecionado no combo se ele estiver entre os habilitados
        contrato_alocado_id = None
        if contrato_preferencial and int(contrato_preferencial.id) in candidatos_ids:
            diag_pref = verificar_disponibilidade_agenda(
                id_local=empresa_id,
                id_profissional=int(contrato_preferencial.id),
                data_inicio_proposta=cursor_inicio,
                duracao_minutos=dur_item
            )
            if diag_pref.get('status_sugerido') == 'confirmado':
                contrato_alocado_id = int(contrato_preferencial.id)

        # Caso o preferencial não tenha habilidade ou esteja ocupado, tenta os demais habilitados
        if contrato_alocado_id is None:
            for cand_id in candidatos_ids:
                diag_cand = verificar_disponibilidade_agenda(
                    id_local=empresa_id,
                    id_profissional=cand_id,
                    data_inicio_proposta=cursor_inicio,
                    duracao_minutos=dur_item
                )
                if diag_cand.get('status_sugerido') == 'confirmado':
                    contrato_alocado_id = cand_id
                    break

        # Se nenhum candidato deu 'confirmado' exato, mantém o preferencial (se habilitado) ou o primeiro candidato
        status_item = 'confirmado'
        if contrato_alocado_id is None:
            if contrato_preferencial and int(contrato_preferencial.id) in candidatos_ids:
                contrato_alocado_id = int(contrato_preferencial.id)
            elif candidatos_ids:
                contrato_alocado_id = candidatos_ids[0]
            status_item = 'pendente'

        itens_planejados.append({
            'servico': srv,
            'servico_id': srv.id,
            'contrato_id': contrato_alocado_id,
            'ordem_execucao': ordem_idx,
            'inicio': cursor_inicio,
            'fim': fim_item,
            'duracao_minutos': dur_item,
            'preco_unitario': preco_item,
            'status_item': status_item
        })

        # Próximo serviço começa onde este termina
        cursor_inicio = fim_item

    data_hora_fim_total = itens_planejados[-1]['fim'] if itens_planejados else data_inicio
    preco_final = float(preco_fallback) if (preco_form_informado := (preco_fallback is not None and preco_fallback > 0 and not servicos_sel)) else preco_total
    if not preco_final and preco_fallback is not None and preco_fallback > 0:
        preco_final = float(preco_fallback)

    return itens_planejados, data_hora_fim_total, preco_final


@agenda_bp.route('/empresa/<int:empresa_id>/balcao/agendar', methods=['POST'])
@login_required
@requer_modulo('agenda')
def criar_agendamento_balcao(empresa_id):
    """
    📌 AGENDAMENTO MANUAL NO BALCÃO (PRESENCIAL, TELEFONE, WHATSAPP)
    Planeja serviços em sequência, aloca especialistas habilitados (contrato.id Integer)
    e persiste AghAgendamento + AghAgendamentoItem.
    """
    usuario_uuid = (
        str(
            getattr(current_user, 'uuid_colaborador', None)
            or getattr(current_user, 'id_cadastro_cliente', None)
            or getattr(current_user, 'uuid', None)
            or getattr(current_user, 'id', '')
        )
        .strip()
        .lower()
    )

    contrato_operador = ColaboradorContrato.query.filter(
        ColaboradorContrato.id_local == empresa_id,
        ColaboradorContrato.id_cadastro_cliente == usuario_uuid,
        ColaboradorContrato.status_profissional == 'ativo',
        ColaboradorContrato.data_desligamento.is_(None)
    ).first()
    is_super_admin = bool(getattr(current_user, 'is_admin', False))

    if not contrato_operador and not is_super_admin:
        flash("Você não tem permissão para agendar no balcão desta empresa.", "warning")
        return redirect(url_for('agenda.dashboard_cliente'))

    id_local = request.form.get('id_local', type=int) or empresa_id
    prof_selecionado_raw = (request.form.get('id_profissional') or '').strip()
    data_hora_str = (request.form.get('data_hora_atendimento') or '').strip()
    preco_form = request.form.get('preco_cobrado', type=float)

    raw_servicos = request.form.getlist('id_servico[]') or request.form.getlist('id_servico')
    servico_ids = []
    for item in raw_servicos:
        if isinstance(item, str) and ',' in item:
            servico_ids.extend([int(x.strip()) for x in item.split(',') if x.strip().isdigit()])
        elif str(item).isdigit():
            servico_ids.append(int(item))

    if not data_hora_str:
        flash("❌ A data e hora do atendimento são obrigatórias.", "danger")
        return redirect(url_for('agenda.dashboard_empresa', empresa_id=empresa_id))

    try:
        data_inicio = datetime.strptime(data_hora_str, "%Y-%m-%d %H:%M")
    except ValueError:
        flash("❌ Formato de data e hora inválido. Use AAAA-MM-DD HH:MM.", "danger")
        return redirect(url_for('agenda.dashboard_empresa', empresa_id=empresa_id))

    # Bloqueio de agendamento retroativo no dia atual
    agora_local = datetime.now(ZoneInfo('America/Sao_Paulo')).replace(tzinfo=None)
    if data_inicio.date() == agora_local.date() and data_inicio < agora_local:
        flash("❌ Não é permitido agendar em um horário que já passou no dia de hoje.", "danger")
        return redirect(
            url_for('agenda.dashboard_empresa', empresa_id=empresa_id, data=data_inicio.strftime('%Y-%m-%d'))
        )

    fechado, motivo_fechamento = _verificar_fechamento_data_balcao(id_local, data_inicio.date())
    if fechado:
        flash(f"⚠️ Atenção: data marcada como indisponível/fechada ({motivo_fechamento}).", "warning")

    # Resolve contrato preferencial selecionado no combo (se informado)
    contrato_preferencial = None
    if prof_selecionado_raw:
        contratos_empresa = ColaboradorContrato.query.filter(
            ColaboradorContrato.id_local == id_local,
            ColaboradorContrato.status_profissional == 'ativo',
            ColaboradorContrato.data_desligamento.is_(None)
        ).all()
        alvo = prof_selecionado_raw.lower()
        for c in contratos_empresa:
            c_id_str = str(c.id).strip().lower() if c.id is not None else ''
            c_cad_str = str(c.id_cadastro_cliente or '').strip().lower()
            c_usr_str = str(c.id_usuario or '').strip().lower()
            if alvo in {c_id_str, c_cad_str, c_usr_str}:
                contrato_preferencial = c
                break

    servicos_sel, duracao_calculada, preco_composicao = _calcular_composicao_servicos_balcao(
        empresa_id=id_local,
        servico_ids=servico_ids,
        valor_fallback=preco_form
    )
    duracao_fallback = request.form.get('duracao_servico', type=int) or duracao_calculada or 60
    preco_fallback = preco_form if (preco_form is not None and preco_form > 0) else preco_composicao

    itens_planejados, data_hora_fim_total, preco_total = _montar_plano_atendimento_balcao(
        empresa_id=id_local,
        data_inicio=data_inicio,
        servicos_sel=servicos_sel,
        duracao_fallback=duracao_fallback,
        preco_fallback=preco_fallback,
        contrato_preferencial=contrato_preferencial
    )

    if not itens_planejados or any(item['contrato_id'] is None for item in itens_planejados):
        flash("❌ Não há profissional habilitado disponível para atender todos os serviços neste horário.", "danger")
        return redirect(
            url_for('agenda.dashboard_empresa', empresa_id=empresa_id, data=data_inicio.strftime('%Y-%m-%d'))
        )

    # Se algum item não conseguiu encaixe 'confirmado' limpo, avisa e não confirma cegamente
    itens_pendentes = [item for item in itens_planejados if item['status_item'] != 'confirmado']
    if itens_pendentes and len(itens_planejados) > 1:
        flash("❌ Não foi possível confirmar disponibilidade para todos os serviços na sequência solicitada.", "danger")
        return redirect(
            url_for('agenda.dashboard_empresa', empresa_id=empresa_id, data=data_inicio.strftime('%Y-%m-%d'))
        )
    elif itens_pendentes:
        # Para serviço único, confirma o item alocado no contrato resolvido
        for item in itens_pendentes:
            item['status_item'] = 'confirmado'

    profissional_principal_id = int(itens_planejados[0]['contrato_id'])
    servico_id_principal = itens_planejados[0]['servico_id']
    preco_cobrado_final = preco_total if preco_total > 0 else float(preco_form or 0.0)

    beneficiario_id = None
    cliente_id = request.form.get('id_cliente') or None

    novo_agendamento = AghAgendamento(
        empresa_id=id_local,
        cliente_id=cliente_id,
        beneficiario_id=beneficiario_id,
        valor_total=preco_cobrado_final,
        data_hora_inicio=data_inicio,
        data_hora_fim=data_hora_fim_total,
        status='confirmado',
        tipo_origem='manual'
    )
    db.session.add(novo_agendamento)
    db.session.flush()

    for item in itens_planejados:
        novo_item = AghAgendamentoItem(
            agendamento_id=novo_agendamento.id,
            servico_id=item['servico_id'],
            colaborador_id_contrato=str(item['contrato_id']),
            ordem_execucao=item['ordem_execucao'],
            duracao_minutos=int(item['duracao_minutos']),
            data_hora_inicio=item['inicio'],
            data_hora_fim=item['fim'],
            preco_unitario=item['preco_unitario'],
            status_item=item['status_item'],
        )
        db.session.add(novo_item)

    # Opcional: gera link temporário de 24h na fila de ativação para o cliente
        # Opcional: gera link temporário de 24h na fila de ativação para o cliente
        if request.form.get('gerar_fila_ativacao') == '1':
            nome_cli = (request.form.get('nome') or '').strip()
            cpf_limpo = re.sub(r'\D', '', request.form.get('cpf') or '')
            whatsapp_cli = (request.form.get('whatsapp') or '').strip()
            email_cli = (request.form.get('email') or '').strip().lower()

            if nome_cli and cpf_limpo:
                usuario_core = None
                try:
                    if 'ModCadastroCliente' in globals() and hasattr(ModCadastroCliente, 'cpf'):
                        cli_obj = ModCadastroCliente.query.filter_by(cpf=cpf_limpo).first()
                        if cli_obj and getattr(cli_obj, 'usuario_id', None):
                            usuario_core = db.session.get(Usuario, cli_obj.usuario_id)
                    elif hasattr(Usuario, 'cpf'):
                        usuario_core = Usuario.query.filter_by(cpf=cpf_limpo).first()
                except Exception:
                    usuario_core = None

                agora = datetime.now(timezone.utc)
                campos_limbo = {
                    'usuario_id': usuario_core.id if usuario_core else None,
                    'nome': nome_cli,
                    'whatsapp': whatsapp_cli or '',
                    'email': email_cli or None,
                    'data_disparo': agora,
                    'data_expiracao': agora + timedelta(hours=24),
                    'data_tentativa_abertura': None,
                }
                if hasattr(ModFilaAtivacaoCliente, 'agendamento_id'):
                    campos_limbo['agendamento_id'] = novo_agendamento.id

                novo_limbo = ModFilaAtivacaoCliente(**campos_limbo)
                db.session.add(novo_limbo)

    db.session.commit()
    flash("✅ Agendamento manual realizado com sucesso!", "success")
    return redirect(
        url_for('agenda.dashboard_empresa', empresa_id=empresa_id, data=data_inicio.strftime('%Y-%m-%d'))
    )


@agenda_bp.route('/api/agenda/notificacoes-pendentes', methods=['GET'])
@login_required
def verificar_notificacoes_app():
    """
    Consulta se o cliente logado possui agendamentos com aceite de reagendamento/substituição pendente.
    """
    # Garante a busca pelo usuário autenticado na sessão
    cliente_id = str(current_user.id)

    pendencia = AghAgendamento.query.filter_by(
        cliente_id=cliente_id,
        status='reagendamento_pendente'
    ).order_by(AghAgendamento.id.desc()).first()

    if not pendencia:
        return jsonify({"possui_pendencia": False}), 200

    profissional_substituto = ColaboradorContrato.query.get(pendencia.profissional_id) if hasattr(AghAgendamento, 'profissional_id') else None
    nome_profissional = getattr(profissional_substituto, 'nome', 'Profissional Técnico')

    valor_cobrado = float(getattr(pendencia, 'valor_total', 0.0) or getattr(pendencia, 'preco_cobrado', 0.0) or 0.0)

    return jsonify({
        "possui_pendencia": True,
        "dados_remanejamento": {
            "id_agendamento": pendencia.id,
            "data_hora": pendencia.data_hora_inicio.strftime('%Y-%m-%d %H:%M'),
            "data_formatada": pendencia.data_hora_inicio.strftime('%d/%m às %H:%M'),
            "preco_cobrado": valor_cobrado,
            "profissional_sugerido": nome_profissional,
            "alerta_mensagem": f"O seu horário original estava indisponível, mas garantimos sua vaga com o profissional {nome_profissional}. Deseja aceitar a substituição?"
        }
    }), 200


@agenda_bp.route('/api/agenda/responder-remanejamento', methods=['POST'])
def responder_remanejamento_cliente():
    """Processa a decisão do cliente ('aceitar', 'recusar', 'rejeitar')."""
    data = request.get_json() or {}
    id_agendamento = data.get('id_agendamento')
    decisao_cliente = data.get('decisao')

    if not id_agendamento or not decisao_cliente:
        return jsonify({"erro": "Parâmetros inválidos. Informe id_agendamento e decisao."}), 400

    agendamento = AghAgendamento.query.get(id_agendamento)
    if not agendamento:
        return jsonify({"erro": "Agendamento não localizado."}), 404

    if agendamento.status != 'reagendamento_pendente':
        return jsonify({"erro": "Este agendamento já foi processado ou expirou."}), 400

    if decisao_cliente == 'aceitar':
        agendamento.status = 'confirmado'
        db.session.commit()
        return jsonify({
            "sucesso": True,
            "status_final": "confirmado",
            "acao_app": "fechar_modal_sucesso",
            "mensagem": "Perfeito! Seu atendimento foi confirmado com o novo profissional."
        }), 200

    elif decisao_cliente in ['recusar', 'rejeitar']:
        agendamento.status = 'cancelado'
        db.session.commit()
        return jsonify({
            "sucesso": True,
            "status_final": "cancelado",
            "acao_app": "abrir_tela_calendario",
            "mensagem": "Reserva liberada. Escolha um novo horário de sua preferência."
        }), 200

    return jsonify({"erro": "Decisão inválida. Utilize 'aceitar', 'recusar' ou 'rejeitar'."}), 400


@agenda_bp.route('/painel/<int:id_local_alvo>')
@login_required
def acessar_estabelecimento(id_local_alvo):
    """
    📌 TRIAGEM CONTEXTUAL DO MÓDULO AGENDA
    Alterna o contexto do usuário na sessão entre Painel Operacional (Balcão) e Perfil Cliente (Vitrine).
    """
    # -------------------------------------------------------------------------
    # 1. IDENTIFICAÇÃO DOS IDENTIFICADORES DO USUÁRIO LOGADO
    # -------------------------------------------------------------------------
    user_uuid_str = str(current_user.id)
    cad_cliente_uuid = str(getattr(current_user, 'id_cadastro_cliente', ''))

    # -------------------------------------------------------------------------
    # 2. VERIFICAÇÃO DE PROPRIETÁRIO / GESTOR DA EMPRESA
    # -------------------------------------------------------------------------
    empresa = EseEmpresa.query.get_or_404(id_local_alvo)
    proprietario_id_empresa = getattr(empresa, 'proprietario_id', None) or getattr(empresa, 'usuario_proprietario_id',
                                                                                   None)

    # Compara convertendo para string por segurança de tipo (UUID vs INT)
    eh_proprietario = (str(proprietario_id_empresa) == user_uuid_str) if proprietario_id_empresa else False

    # -------------------------------------------------------------------------
    # 3. BUSCA DO CONTRATO ATIVO DO COLABORADOR
    # -------------------------------------------------------------------------
    contrato = ColaboradorContrato.query.filter(
        ColaboradorContrato.id_local == id_local_alvo,
        ColaboradorContrato.status_profissional == 'ativo',
        ColaboradorContrato.data_desligamento.is_(None),
        or_(
            ColaboradorContrato.id_cadastro_cliente == cad_cliente_uuid,
            ColaboradorContrato.id_cadastro_cliente == user_uuid_str
        )
    ).first()

    # -------------------------------------------------------------------------
    # 4. CHAVEAMENTO PARA MODO INTERNO (OPERACIONAL / BALCÃO)
    # -------------------------------------------------------------------------
    if contrato or eh_proprietario:
        session['autenticado_modulo_agenda'] = True
        session['modo_visao'] = 'balcao'
        session['local_contexto_id'] = id_local_alvo

        if eh_proprietario:
            session['nivel_acesso_atual'] = 999
            session['papel_nome'] = 'Proprietário / Gestor'
            nome_cargo = 'Proprietário'
        else:
            session['nivel_acesso_atual'] = getattr(contrato, 'nivel_acesso', getattr(contrato, 'papel_nivel', 300))
            session['papel_nome'] = getattr(contrato, 'papel_nome', 'Colaborador')
            nome_cargo = contrato.cargo.nome_cargo if getattr(contrato, 'cargo', None) else 'Colaborador'

        flash(f"Modo interno ativado: {nome_cargo}", "success")

        # Redireciona para o painel operacional do módulo agenda
        return redirect(url_for('agenda.painel_interno_loja', id_local=id_local_alvo))

    # -------------------------------------------------------------------------
    # 5. FALLBACK PARA CLIENTE COMUM (VISÃO PÚBLICA / VITRINE)
    # -------------------------------------------------------------------------
    session['modo_visao'] = 'cliente'
    session['nivel_acesso_atual'] = 10
    session['local_contexto_id'] = id_local_alvo

    return redirect(url_for('agenda.detalhe_empresa', empresa_id=id_local_alvo))


from datetime import timedelta  # Certifique-se de que timedelta está importado


@agenda_bp.route('/dashboard', methods=['GET'])
@login_required
def dashboard_cliente():
    """📌 DASHBOARD PRINCIPAL DO MÓDULO AGENDA (PWA CLIENTE)"""

    cliente = current_user
    ficha_pendente = None

    agora = obter_hora_local()
    agora_naive = agora.replace(tzinfo=None) if hasattr(agora, 'tzinfo') and agora.tzinfo else agora

    # ==================================================================================
    # 🎯 RESOLUÇÃO DA FOTO DO PERFIL VIA ModVinculoModulo
    # ==================================================================================
    cpf_bruto = getattr(cliente, 'cpf', '')
    cpf_limpo = re.sub(r'\D', '', str(cpf_bruto)) if cpf_bruto else None

    cpf_hash_calculado = getattr(cliente, 'cpf_hash', None)
    if not cpf_hash_calculado and cpf_limpo and hasattr(EseConviteColaborador, 'gerar_hash_cpf'):
        cpf_hash_calculado = EseConviteColaborador.gerar_hash_cpf(cpf_limpo)

    email_alvo = (
            session.get('email_modulo_agenda')
            or getattr(cliente, 'email', None)
            or session.get('email')
    )

    foto_perfil_url = None

    if cpf_hash_calculado and email_alvo:
        email_alvo = str(email_alvo).strip().lower()

        vinculo_agenda = ModVinculoModulo.obter_vinculo_cliente(
            modulo_slug='agenda',
            cpf_hash=cpf_hash_calculado,
            email=email_alvo
        )

        if vinculo_agenda and vinculo_agenda.ativo:
            foto_perfil_url = vinculo_agenda.url_foto_perfil

    cliente.url_foto_perfil = foto_perfil_url

    id_atendido_uuid = str(cliente.id).strip() if getattr(cliente, 'id', None) else None
    nome_ref = getattr(cliente, 'nome', '') or getattr(cliente, 'nome_completo', '') or 'Cliente'
    inicial_atendido = nome_ref[0].upper() if nome_ref else 'C'
    whatsapp_cliente = getattr(cliente, 'whatsapp', '') or getattr(cliente, 'telefone', '') or ''

    # 📋 VERIFICAÇÃO DE FICHA / CONVITE DE COLABORADOR PENDENTE
    if cpf_hash_calculado:
        try:
            ficha_pendente = EseConviteColaborador.query.filter_by(
                cpf_hash=cpf_hash_calculado,
                status='pendente'
            ).first()
        except Exception as err:
            print(f"[Dashboard Cliente] Erro ao buscar ficha pendente: {err}")

    # ==================================================================================
    # 🔒 VALIDAÇÃO ROBUSTA DE COLABORADOR ATIVO (PARA EXIBIÇÃO DE RELATÓRIOS/INDICADORES)
    # ==================================================================================
    cliente_uuid_str = str(getattr(cliente, 'id', '')).strip()
    contratos_ativos_usuario = []
    if cliente_uuid_str:
        try:
            contratos_ativos_usuario = ColaboradorContrato.query.filter_by(
                id_cadastro_cliente=cliente_uuid_str,
                status_profissional='ativo'
            ).all()
        except Exception as err:
            print(f"[Dashboard Cliente] Erro ao checar contratos ativos do usuário: {err}")

    # Define a flag global na sessão e na variável de contexto
    colaborador_ativo = len(contratos_ativos_usuario) > 0
    session['colaborador_ativo'] = colaborador_ativo

    # ----------------------------------------------------------------------------------
    # 2. BRANDING DA EMPRESA (CONTEXTO ATIVO) E BUSCA DE COLABORADORES
    # ----------------------------------------------------------------------------------
    local_id_ativo = (
            session.get('local_contexto_id')
            or session.get('local_id_atual')
            or session.get('empresa_operavel_id')
            or session.get('empresa_id')
    )
    colaboradores_elegiveis = []
    empresa_ativa = None

    if local_id_ativo:
        try:
            empresa_ativa = EseEmpresa.query.filter(
                (EseEmpresa.local_id == local_id_ativo)
                | (EseEmpresa.id == local_id_ativo)
            ).first()

            if empresa_ativa:
                session['empresa_id'] = empresa_ativa.id
                session['empresa_nome'] = empresa_ativa.nome
                session['empresa_cor_primaria'] = empresa_ativa.cor_primaria or '#111827'
                session['empresa_cor_secundaria'] = empresa_ativa.cor_secundaria or '#6B7280'

                colaboradores_elegiveis = buscar_colaboradores_elegiveis(id_local=empresa_ativa.id)
        except Exception as err:
            print(f"[Dashboard Cliente] Erro ao carregar empresa ativa: {err}")

    # ----------------------------------------------------------------------------------
    # 3. NOTIFICAÇÕES (DESENCOPOSTO E ISOLADO)
    # ----------------------------------------------------------------------------------
    notificacoes = []
    total_nao_lidas = 0

    try:
        user_id_str = str(cliente.id).strip()

        notificacoes = AghNotificacao.query.filter(
            AghNotificacao.destinatario_id == user_id_str,
            AghNotificacao.lida.is_(False)
        ).order_by(AghNotificacao.id.desc()).all()

        total_nao_lidas = len(notificacoes)
    except Exception as err:
        db.session.rollback()
        print(f"[Dashboard Cliente] Aviso ao carregar notificações: {err}")
        notificacoes = []
        total_nao_lidas = 0

    # ----------------------------------------------------------------------------------
    # 4. HISTÓRICO E AGENDAMENTOS ATIVOS
    # ----------------------------------------------------------------------------------
    ultimos_agendamentos = []
    agendamentos_ativos = []
    agendamentos_ausente_pendentes = []

    try:
        opcoes_carregamento = [
            joinedload(AghAgendamento.empresa),
            selectinload(AghAgendamento.itens)
        ]

        # 1. Busca o histórico dos últimos agendamentos
        ultimos_agendamentos = (
            AghAgendamento.query.options(*opcoes_carregamento)
            .filter_by(cliente_id=cliente.id)
            .order_by(AghAgendamento.data_hora_inicio.desc())
            .limit(10)
            .all()
        )

        # 2. Busca os agendamentos ativos
        agendamentos_brutos = (
            AghAgendamento.query.options(*opcoes_carregamento)
            .filter_by(cliente_id=cliente.id)
            .filter(
                AghAgendamento.status.in_(
                    ['agendado', 'confirmado', 'aguardando', 'em_atendimento', 'em_andamento', 'soft_lock']))
            .order_by(AghAgendamento.data_hora_inicio.asc())
            .all()
        )

        # Mapeamento dos profissionais
        todos_agendamentos_lista = ultimos_agendamentos + agendamentos_brutos
        uuids_colaboradores = set()

        for ag_ref in todos_agendamentos_lista:
            itens_ag = ag_ref.itens.all() if hasattr(ag_ref.itens, 'all') else getattr(ag_ref, 'itens', [])
            for srv_item in itens_ag:
                colab_uuid = getattr(srv_item, 'colaborador_id_contrato', None)
                if colab_uuid:
                    uuids_colaboradores.add(str(colab_uuid).strip())

        mapa_colaboradores = {}
        if uuids_colaboradores:
            colabs_db = ColaboradorContrato.query.filter(
                (ColaboradorContrato.id.in_(list(uuids_colaboradores))) |
                (ColaboradorContrato.id_cadastro_cliente.in_(list(uuids_colaboradores)))
            ).all()

            for colab in colabs_db:
                mapa_colaboradores[str(colab.id)] = colab
                if getattr(colab, 'id_cadastro_cliente', None):
                    mapa_colaboradores[str(colab.id_cadastro_cliente).strip()] = colab
                if getattr(colab, 'uuid_colaborador', None):
                    mapa_colaboradores[str(colab.uuid_colaborador).strip()] = colab

        for ag_ref in todos_agendamentos_lista:
            itens_ag = ag_ref.itens.all() if hasattr(ag_ref.itens, 'all') else getattr(ag_ref, 'itens', [])

            for srv_item in itens_ag:
                colab_uuid = str(getattr(srv_item, 'colaborador_id_contrato', '') or '').strip()
                colab_obj = mapa_colaboradores.get(colab_uuid)

                if colab_obj:
                    nome_resolvido = (
                            getattr(colab_obj, 'nome', None) or
                            getattr(colab_obj, 'nome_completo', None) or
                            getattr(getattr(colab_obj, 'usuario', None), 'nome', None) or
                            'Profissional'
                    )
                    foto_resolvida = (
                            getattr(colab_obj, 'url_foto_profissional', None) or
                            getattr(colab_obj, 'foto_url', None) or
                            getattr(colab_obj, 'url_foto_perfil', None) or
                            getattr(getattr(colab_obj, 'usuario', None), 'url_foto_perfil', None)
                    )

                    srv_item.nome_prof_exibicao = nome_resolvido
                    srv_item.foto_prof_exibicao = foto_resolvida
                    srv_item.profissional = colab_obj
                else:
                    srv_item.nome_prof_exibicao = 'Profissional'
                    srv_item.foto_prof_exibicao = None
                    srv_item.profissional = None

        # Conciliação de horários/atrasos
        houve_alteracao_banco = False

        for ag in agendamentos_brutos:
            ag.atrasado = False
            ag.mensagem_atraso = None

            if ag.data_hora_fim < agora_naive or (ag.status == 'soft_lock' and ag.data_hora_inicio < agora_naive):
                ag.is_nao_executado = True
                ag.status = 'cancelado' if ag.status == 'soft_lock' else 'ausente_pendente'
                houve_alteracao_banco = True

                if ag not in agendamentos_ausente_pendentes:
                    agendamentos_ausente_pendentes.append(ag)
            else:
                if ag.status in ['agendado', 'confirmado', 'aguardando']:
                    if agora_naive > ag.data_hora_inicio:
                        ag.atrasado = True
                        ag.mensagem_atraso = (
                            'O profissional está finalizando o atendimento anterior. '
                            'Acompanhe a chamada no painel.'
                        )

                agendamentos_ativos.append(ag)

        if houve_alteracao_banco:
            try:
                db.session.commit()
            except Exception as e:
                db.session.rollback()
                print(f"[Dashboard Cliente] Erro no commit de ausências: {e}")

    except Exception as err:
        db.session.rollback()
        print(f"[Dashboard Cliente] Erro na consulta de agendamentos: {err}")

    # ----------------------------------------------------------------------------------
    # 🎯 4.5. BENEFICIÁRIOS / PERSONAS DO CLIENTE (BUSCA PURA VIA UUID CHAR 36)
    # ----------------------------------------------------------------------------------
    beneficiarios_cliente = []
    try:
        if cliente_uuid_str:
            beneficiarios_cliente = ClienteBeneficiario.query.filter_by(
                cliente_id=cliente_uuid_str,
                ativo=True
            ).order_by(ClienteBeneficiario.nome.asc()).all()
    except Exception as err:
        print(f"[Dashboard Cliente] Erro ao carregar beneficiários: {err}")

    # ----------------------------------------------------------------------------------
    # 5. VERIFICAÇÃO DE AVALIAÇÃO PENDENTE (BASEADA NO BANCO DE GESTÃO)
    # ----------------------------------------------------------------------------------
    from sqlalchemy import not_, select

    agendamento_pendente_avaliacao = None
    colaborador_alvo_avaliacao = None

    if current_user.is_authenticated:
        # 1. Subquery moderna para evitar o aviso do SQLAlchemy
        agendamentos_ja_avaliados_subq = select(AvaliacaoUniversal.origem_id).filter(
            AvaliacaoUniversal.modulo_origem == 'agenda',
            AvaliacaoUniversal.cliente_id == str(current_user.id)
        ).scalar_subquery()

        # 2. Busca o agendamento concluído mais recente que AINDA NÃO FOI AVALIADO
        agendamento_pendente_avaliacao = AghAgendamento.query.join(
            AghAgendamentoEncerramento, AghAgendamento.id == AghAgendamentoEncerramento.agendamento_id
        ).filter(
            AghAgendamento.cliente_id == current_user.id,
            AghAgendamento.status == 'concluido',
            AghAgendamentoEncerramento.data_hora_encerramento.isnot(None),
            not_(AghAgendamento.id.in_(agendamentos_ja_avaliados_subq))
        ).order_by(AghAgendamento.data_hora_fim.desc()).first()

        if agendamento_pendente_avaliacao:
            encerramento = AghAgendamentoEncerramento.query.filter_by(
                agendamento_id=agendamento_pendente_avaliacao.id
            ).first()

            if encerramento and encerramento.colaborador_contrato:
                colaborador_alvo_avaliacao = getattr(
                    encerramento.colaborador_contrato,
                    'colaborador',
                    encerramento.colaborador_contrato
                )

    # ----------------------------------------------------------------------------------
    # 6. EMPRESAS FAVORITAS (FILTRADAS POR MÓDULO AGENDA ATIVO/VIGENTE)
    # ----------------------------------------------------------------------------------
    empresas_favoritas = []
    try:
        favoritos_rel = (
            UsuarioFavorito.query.options(joinedload(UsuarioFavorito.empresa))
            .filter(
                UsuarioFavorito.usuario_id == cliente.id,
                UsuarioFavorito.empresa_id.isnot(None)
            )
            .all()
        )

        empresas_candidatas = [fav.empresa for fav in favoritos_rel if fav.empresa]
        ids_candidatos = [emp.id for emp in empresas_candidatas if getattr(emp, 'id', None) is not None]

        empresas_validas_ids = set()
        if ids_candidatos:
            agora_utc = datetime.now(timezone.utc)
            agora_naive_utc = agora_utc.replace(tzinfo=None)

            filtros_mod = [
                ModEmpresaModulo.empresa_id.in_(ids_candidatos),
                ModEmpresaModulo.ativo == True,
                or_(
                    ModEmpresaModulo.data_vencimento.is_(None),
                    ModEmpresaModulo.data_vencimento >= agora_utc,
                    ModEmpresaModulo.data_vencimento >= agora_naive_utc
                )
            ]
            if hasattr(ModEmpresaModulo, 'modulo_slug'):
                filtros_mod.append(ModEmpresaModulo.modulo_slug == 'agenda')
            elif hasattr(ModEmpresaModulo, 'modulo'):
                filtros_mod.append(ModEmpresaModulo.modulo == 'agenda')

            modulos_ativos = ModEmpresaModulo.query.filter(*filtros_mod).all()
            empresas_validas_ids = {m.empresa_id for m in modulos_ativos if
                                    getattr(m, 'empresa_id', None) is not None}

        for emp in empresas_candidatas:
            if emp.id not in empresas_validas_ids:
                continue

            # Se houver local_fisico carregado/vinculado com status_operacional, respeita ativo/verificado
            loc = getattr(emp, 'local_fisico', None)
            status_loc = getattr(loc, 'status_operacional', None) if loc else None
            if status_loc is not None and status_loc not in ('ativo', 'verificado'):
                continue

            empresas_favoritas.append(emp)
    except Exception as err:
        print(f"[Dashboard Cliente] Erro ao carregar empresas favoritas: {err}")

    # ----------------------------------------------------------------------------------
    # 7. VÍNCULO OPERACIONAL & PUBLICIDADE
    # ----------------------------------------------------------------------------------
    exibir_switch_operacional = False
    if empresa_ativa:
        try:
            vinculo_existente = ColaboradorContrato.query.filter(
                ColaboradorContrato.id_local == empresa_ativa.id,
                ColaboradorContrato.status_profissional == 'ativo',
                ColaboradorContrato.data_desligamento.is_(None),
                ColaboradorContrato.id_usuario == cliente.id
            ).first()

            exibir_switch_operacional = vinculo_existente is not None
        except Exception as err:
            print(f"[Dashboard Cliente] Erro ao checar vínculo operacional: {err}")

    publicidade_ativa = None
    try:
        publicidade_ativa = obter_publicidade_agenda(
            cliente=cliente, empresa_agendada_id=session.get('empresa_id')
        )
    except Exception as err:
        print(f"[Dashboard Cliente] Erro ao obter publicidade: {err}")

    if not publicidade_ativa:
        publicidade_ativa = {
            'id': 'house_core',
            'titulo': 'Sua Empresa Aqui no FeedIn',
            'texto_formatado': 'Divulgue seus serviços na nossa agenda!',
            'tag_referencia_nome': 'FeedIn Soluções',
            'link_destino': None,
            'botao_texto': 'Saiba Mais',
            'is_house_ad': True,
        }

    # ----------------------------------------------------------------------------------
    # 8. CONSUMAÇÕES E COMANDA DO CLIENTE (Com Depuração Detalhada)
    # ----------------------------------------------------------------------------------
    produtos_agrupados = []
    pedidos_cliente = []
    pedidos_equipe = []
    total_consumacao = 0.0
    cobranca_ativa = None

    agendamento_ativo = agendamentos_ativos[0] if agendamentos_ativos else None

    # 1. Busca direta: Cobrança aberta por cliente_id
    if cliente_uuid_str and empresa_ativa:
        cobranca_ativa = Cobranca.query.filter(
            Cobranca.cliente_id == cliente_uuid_str,
            Cobranca.empresa_id == empresa_ativa.id,
            Cobranca.status.in_(['PENDENTE', 'ABERTA', 'EM_ANDAMENTO'])
        ).order_by(Cobranca.id.desc()).first()

    # 2. Fallback: Se não achou por cliente_id, busca via agendamento_ativo
    if not cobranca_ativa and agendamento_ativo:
        cobranca_ativa = Cobranca.query.filter_by(
            origem_tipo='AGENDAMENTO',
            origem_id=agendamento_ativo.id
        ).filter(Cobranca.status.in_(['PENDENTE', 'ABERTA', 'EM_ANDAMENTO'])).first()

    # 3. Busca direta dos itens em pdv_comanda_itens
    if cobranca_ativa:
        itens_pdv = PdvComandaItem.query.filter_by(cobranca_id=cobranca_ativa.id).all()

        for item in itens_pdv:
            v_unit = float(getattr(item, 'preco_unitario', 0.0) or getattr(item, 'valor_unitario', 0.0) or 0.0)
            qtd = int(getattr(item, 'quantidade', 1) or 1)
            v_tot = float(getattr(item, 'valor_total', 0.0) or (qtd * v_unit))

            nome_item = (
                    getattr(item, 'nome_produto', None)
                    or getattr(item, 'descricao_item', None)
                    or getattr(item, 'descricao', None)
            )
            if not nome_item and hasattr(item, 'produto_rel') and item.produto_rel:
                nome_item = getattr(item.produto_rel, 'nome', getattr(item.produto_rel, 'descricao', None))
            if not nome_item and hasattr(item, 'produto') and item.produto:
                nome_item = getattr(item.produto, 'nome', getattr(item.produto, 'descricao', None))

            nome_item = nome_item or 'Produto'
            origem_item = str(
                getattr(item, 'origem_lancamento', None) or getattr(item, 'origem_item', 'COLABORADOR')).upper()

            dados_prod = {
                'id': item.id,
                'nome': nome_item,
                'quantidade': qtd,
                'valor_unitario': v_unit,
                'valor_total': v_tot,
                'origem': origem_item
            }

            produtos_agrupados.append(dados_prod)

            if 'AUTO' in origem_item or 'CLIENTE' in origem_item:
                pedidos_cliente.append(dados_prod)
            else:
                pedidos_equipe.append(dados_prod)

            total_consumacao += v_tot

    consumacao_agrupada = {
        'pedidos_cliente': pedidos_cliente,
        'pedidos_equipe': pedidos_equipe,
        'total_geral': total_consumacao
    }

    return render_template(
        'agenda/dashboard_cliente.html',
        agendamento_ativo=agendamento_ativo,
        agendamento_pendente_avaliacao=agendamento_pendente_avaliacao,
        colaborador_alvo_avaliacao=colaborador_alvo_avaliacao,
        consumacao_produtos=produtos_agrupados,
        consumacao_agrupada=consumacao_agrupada,
        total_consumacao=total_consumacao,
        cliente=cliente,
        agora=agora_naive,
        timedelta=timedelta,
        notificacoes=notificacoes,
        total_notificacoes_nao_lidas=total_nao_lidas,
        ultimos_agendamentos=ultimos_agendamentos,
        agendamentos=agendamentos_ativos,
        agendamentos_ausente_pendentes=agendamentos_ausente_pendentes,
        ficha_pendente=ficha_pendente,
        total_nao_lidas=total_nao_lidas,
        empresas_favoritas=empresas_favoritas,
        colaboradores=colaboradores_elegiveis,
        empresa_ativa=empresa_ativa,
        exibir_switch_operacional=exibir_switch_operacional,
        publicidade_ativa=publicidade_ativa,
        id_atendido_uuid=id_atendido_uuid,
        inicial_atendido=inicial_atendido,
        whatsapp_cliente=whatsapp_cliente,
        beneficiarios_cliente=beneficiarios_cliente,
        colaborador_ativo=colaborador_ativo,  # 🎯 INJETADO PARA EXIBIR O GRUPO DE RELATÓRIOS CORRETAMENTE!
    )

# Mapeamento de prioridade da EscalaTrabalhoColaborador
PRIORIDADE_ESCALA = {
    'emergencial': 1,  # Maior prioridade (sobrepõe todas)
    'alternativo': 2,  # Média prioridade (férias, trocas pontuais)
    'padrao': 3        # Menor prioridade (base contratual)
}


def obter_escala_vigente_colaborador(contrato_id, data_alvo):
    """
    📌 MOTOR DE RESOLUÇÃO DE CONFLITOS DE ESCALA
    --------------------------------------------------------------------------------------
    Busca os registros ativos para o 'contrato_id' onde data_inicio <= data_alvo <= data_fim.
    Aplica a regra de precedência: emergencial > alternativo > padrao.
    Retorna o único objeto EscalaTrabalhoColaborador vencedor para o dia.
    """
    # Dia da semana no padrão Python (0=Segunda, 1=Terça ... 6=Domingo)
    dia_semana_py = data_alvo.weekday()

    escalas_candidatas = EscalaTrabalhoColaborador.query.filter(
        EscalaTrabalhoColaborador.contrato_id == contrato_id,
        EscalaTrabalhoColaborador.ativo == True,
        EscalaTrabalhoColaborador.data_inicio <= data_alvo,
        EscalaTrabalhoColaborador.data_fim >= data_alvo
    ).all()

    escalas_validas = []
    for esc in escalas_candidatas:
        # Se 'dia_semana' estiver definido na escala, deve casar com o dia calculado
        if esc.dia_semana is not None:
            if esc.dia_semana == dia_semana_py:
                escalas_validas.append(esc)
        else:
            # Escalas sem dia_semana (ex: emergencial/alternativo cobrindo intervalo de datas continuo)
            escalas_validas.append(esc)

    if not escalas_validas:
        return None  # Colaborador não possui escala ativa neste dia

    # Ordena pela menor pontuação de prioridade (1=emergencial, 2=alternativo, 3=padrao)
    escala_vencedora = min(
        escalas_validas,
        key=lambda e: PRIORIDADE_ESCALA.get(e.tipo_escala, 99)
    )

    return escala_vencedora


def _slot_colide_com_excecoes_parciais(
    data_ref: date,
    inicio_slot: time,
    fim_slot: time,
    excecoes_dia: list
) -> bool:
    """
    Retorna True apenas se o intervalo [inicio_slot, fim_slot] colidir
    com alguma exceção parcial (considera_horario=True) ativa no dia.
    """
    slot_ini_dt = datetime.combine(data_ref, inicio_slot)
    slot_fim_dt = datetime.combine(data_ref, fim_slot)

    for exc in excecoes_dia:
        if not getattr(exc, 'ativo', True):
            continue
        if not getattr(exc, 'considera_horario', False):
            continue
        if not exc.hora_inicio_excecao or not exc.hora_fim_excecao:
            continue

        bloq_ini_dt = datetime.combine(data_ref, exc.hora_inicio_excecao)
        bloq_fim_dt = datetime.combine(data_ref, exc.hora_fim_excecao)

        if slot_ini_dt < bloq_fim_dt and slot_fim_dt > bloq_ini_dt:
            return True

    return False


def calcular_slots_disponiveis_colaborador(
        empresa_id: int,
        contrato_id: int,
        data_alvo,
        taxonomia_id: int = None,
        duracao_minutos_override: int = None
):
    """
    Calcula as janelas livres para um colaborador específico (contrato_id),
    respeitando EseExcecaoCalendario (empresa + colaborador, dia inteiro e parcial),
    expedientes especiais e horários já passados ou ocupados.
    """
    if isinstance(data_alvo, str):
        try:
            data_alvo = datetime.strptime(data_alvo, "%Y-%m-%d").date()
        except ValueError:
            data_alvo = obter_hora_local().date()

    agora = obter_hora_local().replace(tzinfo=None)
    if data_alvo < agora.date():
        return []

    emp_str = str(empresa_id).strip()
    contrato_str = str(contrato_id).strip()

    # 1. Busca todas as exceções ATIVAS do dia (da Empresa e do Colaborador)
    excecoes_dia = EseExcecaoCalendario.query.filter(
        EseExcecaoCalendario.empresa_id == emp_str,
        EseExcecaoCalendario.ativo == True,
        EseExcecaoCalendario.data_inicio <= data_alvo,
        EseExcecaoCalendario.data_fim >= data_alvo,
        or_(
            EseExcecaoCalendario.contrato_id.is_(None),
            EseExcecaoCalendario.contrato_id == '',
            EseExcecaoCalendario.contrato_id == contrato_str
        )
    ).all()

    # Fecha o dia inteiro APENAS se houver exceção de dia todo (considera_horario=False) sem trabalho (trabalha=False)
    dia_fechado = any(
        (not getattr(exc, 'considera_horario', False)) and (not getattr(exc, 'trabalha', False))
        for exc in excecoes_dia
    )
    if dia_fechado:
        return []

    # 2. Resolução da Escala Individual do Colaborador (com eventual sobreposição de expediente especial)
    escala = obter_escala_vigente_colaborador(contrato_id, data_alvo)

    exc_expediente_especial = next(
        (
            exc for exc in excecoes_dia
            if (not getattr(exc, 'considera_horario', False))
            and getattr(exc, 'trabalha', False)
            and exc.inicio_expediente
            and exc.fim_expediente
        ),
        None
    )

    if exc_expediente_especial:
        ini_exp = exc_expediente_especial.inicio_expediente
        fim_exp = exc_expediente_especial.fim_expediente
        ini_int = exc_expediente_especial.inicio_intervalo
        fim_int = exc_expediente_especial.fim_intervalo
    elif escala:
        ini_exp = escala.inicio_expediente
        fim_exp = escala.fim_expediente
        ini_int = escala.inicio_intervalo
        fim_int = escala.fim_intervalo
    else:
        return []  # Sem expediente para este colaborador no dia

    # 3. Duração do Serviço (Prioriza a soma customizada se enviada)
    if duracao_minutos_override and duracao_minutos_override > 0:
        duracao_delta = timedelta(minutes=duracao_minutos_override)
    else:
        servico = EseServicoOferecido.query.filter_by(
            empresa_id=empresa_id,
            taxonomia_id=taxonomia_id
        ).first()

        duracao_str = (servico.tempo_duracao if servico and servico.tempo_duracao else "00:30").strip()
        try:
            h_dur, m_dur = map(int, duracao_str.split(':'))
        except (ValueError, AttributeError):
            h_dur, m_dur = 0, 30

        duracao_delta = timedelta(hours=h_dur, minutes=m_dur)
        if duracao_delta.total_seconds() == 0:
            duracao_delta = timedelta(minutes=30)

    # 4. Agendamentos Existentes do Colaborador no Dia (inclui itens vinculados e atendimentos já realizados)
    inicio_dia = datetime.combine(data_alvo, time.min)
    fim_dia = datetime.combine(data_alvo, time.max)

    status_bloqueantes = [
        'confirmado', 'pendente', 'agendado', 'aguardando',
        'em_andamento', 'em_atendimento', 'concluido', 'finalizado',
        'aguardando_confirmacao_cliente'
    ]

    agendamentos_existentes = (
        AghAgendamento.query
        .outerjoin(AghAgendamento.itens)
        .filter(
            AghAgendamento.empresa_id == empresa_id,
            AghAgendamento.data_hora_inicio >= inicio_dia,
            AghAgendamento.data_hora_inicio <= fim_dia,
            AghAgendamento.status.in_(status_bloqueantes),
            AghAgendamentoItem.colaborador_id_contrato == contrato_str
        )
        .distinct()
        .all()
    )

    # 5. Geração e Filtragem dos Slots
    slots_livres = []
    passo = timedelta(minutes=30)

    dt_expediente_inicio = datetime.combine(data_alvo, ini_exp)
    dt_expediente_fim = datetime.combine(data_alvo, fim_exp)

    dt_intervalo_inicio = datetime.combine(data_alvo, ini_int) if ini_int else None
    dt_intervalo_fim = datetime.combine(data_alvo, fim_int) if fim_int else None

    dt_atual = dt_expediente_inicio
    while dt_atual + duracao_delta <= dt_expediente_fim:
        dt_fim_slot = dt_atual + duracao_delta

        # A) Checa se o slot intercepta o intervalo de almoço/descanso
        em_intervalo = False
        if dt_intervalo_inicio and dt_intervalo_fim:
            if (dt_atual < dt_intervalo_fim) and (dt_fim_slot > dt_intervalo_inicio):
                em_intervalo = True

        # B) Checa bloqueios parciais (considera_horario=True) da empresa ou do colaborador
        em_excecao_parcial = False
        if not em_intervalo:
            em_excecao_parcial = _slot_colide_com_excecoes_parciais(
                data_ref=data_alvo,
                inicio_slot=dt_atual.time(),
                fim_slot=dt_fim_slot.time(),
                excecoes_dia=excecoes_dia
            )

        # C) Checa choque com agendamento do colaborador (janela agendada e janela real)
        tem_conflito = False
        if not em_intervalo and not em_excecao_parcial:
            for ag in agendamentos_existentes:
                ag_ini = ag.data_hora_inicio.replace(tzinfo=None) if ag.data_hora_inicio else None
                ag_fim = ag.data_hora_fim.replace(tzinfo=None) if ag.data_hora_fim else None

                if ag_ini and ag_fim:
                    if (dt_atual < ag_fim) and (dt_fim_slot > ag_ini):
                        tem_conflito = True
                        break

                ag_ini_real = getattr(ag, 'data_hora_inicio_real', None)
                ag_fim_real = getattr(ag, 'data_hora_fim_real', None)
                if ag_ini_real and ag_fim_real:
                    r_ini = ag_ini_real.replace(tzinfo=None)
                    r_fim = ag_fim_real.replace(tzinfo=None)
                    if (dt_atual < r_fim) and (dt_fim_slot > r_ini):
                        tem_conflito = True
                        break

        # D) Checa se é horário passado (se a consulta for para HOJE)
        eh_passado = (data_alvo == agora.date()) and (dt_atual <= agora)

        if not em_intervalo and not em_excecao_parcial and not tem_conflito and not eh_passado:
            slots_livres.append(dt_atual.strftime("%H:%M"))

        dt_atual += passo

    return slots_livres


@agenda_bp.route('/notificacoes/<string:notificacao_id>/marcar-lida', methods=['POST'])
def marcar_notificacao_lida(notificacao_id):
    """
    Endpoint AJAX para marcar uma única notificação como lida/arquivada.
    """
    notificacao = AghNotificacao.query.get(notificacao_id)

    if not notificacao:
        return jsonify({'sucesso': False, 'mensagem': 'Notificação não encontrada.'}), 404

    try:
        # Usa o método nativo que definimos na tabela (atualiza lida=True e data_leitura)
        notificacao.marcar_como_lida()
        db.session.commit()

        return jsonify({
            'sucesso': True,
            'mensagem': 'Notificação arquivada com sucesso.',
            'id': notificacao_id
        }), 200

    except Exception as e:
        db.session.rollback()
        return jsonify({'sucesso': False, 'mensagem': f"Erro ao arquivar: {str(e)}"}), 500


@agenda_bp.route('/estabelecimento/<int:local_id>/boas-vindas', methods=['GET', 'POST'])
def boas_vindas(local_id):

    cliente_id = session.get('user_id')
    destino_original = request.args.get('next')  # Pega a URL de onde o cliente veio

    if request.method == 'POST':
        # Captura os dados inseridos simpaticamente pelo cliente
        apelido = request.form.get('apelido')
        ano_inicio = request.form.get('ano_inicio')

        # Aqui capturaríamos a foto (selfie) temporariamente e salvaríamos no storage, gerando o path
        foto_path = None
        if 'foto' in request.files:
            foto_file = request.files['foto']
            # Lógica para salvar a imagem no servidor e obter a URL...
            foto_path = "/uploads/perfis/" + foto_file.filename

            # Prepara o pacote de dados para enviar ao Auth
        payload = {
            "cliente_id": cliente_id,
            "local_id": local_id,
            "apelido": apelido if apelido else None,
            "foto_path": foto_path,
            "ano_inicio_relacionamento": ano_inicio if ano_inicio else None
        }

        if destino_original:
            return redirect(destino_original)
        return redirect(url_for('agenda.detalhe_empresa', empresa_id=local_id))

        # Despacha para o cofre do Auth gerenciar e salvar
        try:
            requests.post('http://localhost:5000/api/auth/contexto/salvar', json=payload, timeout=5)
        except requests.exceptions.RequestException:
            pass  # Tratar erro de comunicação sem quebrar a tela

        # Tudo pronto! Devolvemos o cliente para a rota onde ele estava agendando
        return redirect(url_for('agenda.escolher_horario', local_id=local_id))

    # Se for GET, renderiza a interface do modal de primeiro acesso
    # Buscamos o nome do local no Core para personalizar a mensagem ("Seja bem-vindo ao Cortes do João!")
    nome_estabelecimento = "Nossa Empresa"  # Buscar do banco do Core usando o local_id

    return render_template('agenda/boas_vindas_onboarding.html',
                           nome_estabelecimento=nome_estabelecimento,
                           local_id=local_id)


def salvar_imagem_perfil_modulo(foto):
    """
    Processa a imagem recebida e SEMPRE converte o resultado para WEBP.

    Processamento:
        - Abre a imagem com Pillow
        - Corrige orientação EXIF
        - Trata transparência
        - Converte para RGB
        - Crop central 1:1
        - Redimensiona para 800x800
        - Salva exclusivamente em WEBP

    Retorna:
        uploads/avatares/perfil_<usuario>_<token>.webp

    Em caso de erro:
        None
    """

    # ==========================================================
    # 1. Validação básica
    # ==========================================================

    if not foto or not hasattr(foto, 'filename') or not foto.filename:
        return None

    # ==========================================================
    # 2. Define SEMPRE o nome/extensão como WEBP
    # ==========================================================

    codigo = secrets.token_hex(8)

    nome_arquivo = (
        f"perfil_{current_user.id}_{codigo}.webp"
    )

    # ==========================================================
    # 3. Diretório físico do módulo Agenda
    # ==========================================================

    pasta_destino = os.path.join(
        current_app.root_path,
        'modules',
        'agenda',
        'static',
        'uploads',
        'avatares'
    )

    os.makedirs(
        pasta_destino,
        exist_ok=True
    )

    caminho_completo = os.path.join(
        pasta_destino,
        nome_arquivo
    )

    try:

        # ======================================================
        # 4. Abre a imagem
        # ======================================================

        img = Image.open(foto)

        # Carrega efetivamente os dados da imagem
        img.load()

        # ======================================================
        # 5. Corrige orientação EXIF
        # ======================================================

        img = ImageOps.exif_transpose(img)

        # ======================================================
        # 6. Converte para RGB
        #
        # Transparência será colocada sobre fundo branco.
        # Isso é importante porque WEBP pode trabalhar com
        # transparência, mas seu avatar está sendo tratado
        # como imagem RGB.
        # ======================================================

        if img.mode in ('RGBA', 'LA'):

            fundo = Image.new(
                'RGB',
                img.size,
                (255, 255, 255)
            )

            fundo.paste(
                img,
                mask=img.getchannel('A')
            )

            img = fundo

        elif img.mode == 'P':

            img = img.convert('RGBA')

            fundo = Image.new(
                'RGB',
                img.size,
                (255, 255, 255)
            )

            fundo.paste(
                img,
                mask=img.getchannel('A')
            )

            img = fundo

        elif img.mode != 'RGB':

            img = img.convert('RGB')

        # ======================================================
        # 7. Crop central 1:1
        # ======================================================

        largura, altura = img.size

        if largura > altura:

            esquerda = (largura - altura) // 2

            img = img.crop((
                esquerda,
                0,
                esquerda + altura,
                altura
            ))

        elif altura > largura:

            topo = (altura - largura) // 2

            img = img.crop((
                0,
                topo,
                largura,
                topo + largura
            ))

        # ======================================================
        # 8. Redimensiona para 800x800
        # ======================================================

        img = img.resize(
            (800, 800),
            Image.Resampling.LANCZOS
        )

        # ======================================================
        # 9. SALVA SEMPRE COMO WEBP
        # ======================================================

        img.save(
            caminho_completo,
            format='WEBP',
            quality=85,
            method=6
        )

        # ======================================================
        # 10. Retorna somente o caminho relativo
        # ======================================================

        return (
            f"uploads/avatares/{nome_arquivo}"
        )

    except Exception as e:

        current_app.logger.exception(
            f"Erro ao processar imagem de perfil: {e}"
        )

        # Remove arquivo incompleto, caso tenha sido criado
        try:
            if os.path.exists(caminho_completo):
                os.remove(caminho_completo)
        except Exception:
            pass

        return None


@agenda_bp.route('/perfil/upload-foto', methods=['POST'])
@login_required
def upload_foto_perfil():
    current_app.logger.info("=== [DEBUG UPLOAD FOTO] INÍCIO DO PROCESSAMENTO ===")

    # ==========================================================
    # 1. Validação do arquivo enviado
    # ==========================================================
    if 'foto' not in request.files:
        current_app.logger.warning("[DEBUG UPLOAD FOTO] Nenhum arquivo recebido no request.files")
        return jsonify({'sucesso': False, 'mensagem': 'Nenhum arquivo enviado.'}), 400

    foto = request.files['foto']

    if not foto or not foto.filename:
        current_app.logger.warning("[DEBUG UPLOAD FOTO] Arquivo recebido está vazio ou sem nome")
        return jsonify({'sucesso': False, 'mensagem': 'Nenhum arquivo selecionado.'}), 400

    current_app.logger.info(f"[DEBUG UPLOAD FOTO] Arquivo recebido: {foto.filename} ({foto.content_type})")

    # ==========================================================
    # 2. Processa e salva a imagem fisicamente
    # ==========================================================
    try:
        caminho_relativo = salvar_imagem_perfil_modulo(foto)
    except Exception as e:
        current_app.logger.exception(f'[DEBUG UPLOAD FOTO] Erro ao salvar imagem no disco: {e}')
        return jsonify({'sucesso': False, 'mensagem': 'Erro ao processar imagem.'}), 500

    if not caminho_relativo:
        current_app.logger.error("[DEBUG UPLOAD FOTO] salvar_imagem_perfil_modulo retornou None/Vazio")
        return jsonify({'sucesso': False, 'mensagem': 'Erro ao processar imagem.'}), 500

    # Normalização do caminho estático
    caminho_relativo = caminho_relativo.replace('\\', '/').lstrip('/')
    if caminho_relativo.startswith('agenda/'):
        caminho_relativo = caminho_relativo[len('agenda/'):]
    if caminho_relativo.startswith('static/'):
        caminho_relativo = caminho_relativo[len('static/'):]

    current_app.logger.info(f"[DEBUG UPLOAD FOTO] Caminho relativo normalizado: '{caminho_relativo}'")

    # ==========================================================
    # 3. Inspeção e Resolução da Identidade (Session, Current User e ModCadastroCliente)
    # ==========================================================

    # Audit das variáveis da Sessão Flask
    session_dump = {
        'cpf_hash': session.get('cpf_hash'),
        'email': session.get('email'),
        'email_modulo_agenda': session.get('email_modulo_agenda'),
        'cliente_modulo_id': session.get('cliente_modulo_id'),
        'usuario_id': session.get('usuario_id')
    }
    current_app.logger.info(f"[DEBUG UPLOAD FOTO] Estado da Session Flask: {session_dump}")

    # Audit do Current User
    current_app.logger.info(
        f"[DEBUG UPLOAD FOTO] current_user Tipo: {type(current_user).__name__} | "
        f"ID: {getattr(current_user, 'id', None)} | "
        f"E-mail: '{getattr(current_user, 'email', None)}' | "
        f"CPF Hash: '{getattr(current_user, 'cpf_hash', None)}'"
    )

    # Identifica o cadastro de cliente correto
    if isinstance(current_user, ModCadastroCliente):
        cadastro_cliente = current_user
    else:
        # Busca prioritária considerando e-mail da sessão para evitar pegar o cadastro errado
        email_sessao = session.get('email_modulo_agenda') or session.get('email')
        query_cadastro = ModCadastroCliente.query.filter_by(usuario_id=getattr(current_user, 'id', None))

        if email_sessao:
            cadastro_cliente = query_cadastro.filter(
                func.lower(ModCadastroCliente.email) == email_sessao.strip().lower()
            ).first()
        else:
            cadastro_cliente = query_cadastro.first()

    # Resolução dos alvos com sanitização e trimming
    cpf_alvo = (
            getattr(cadastro_cliente, 'cpf_hash', None)
            or getattr(current_user, 'cpf_hash', None)
            or session.get('cpf_hash')
    )

    email_alvo = (
            session.get('email_modulo_agenda')
            or getattr(cadastro_cliente, 'email', None)
            or getattr(current_user, 'email', None)
            or session.get('email')
    )

    if cpf_alvo:
        cpf_alvo = str(cpf_alvo).strip()
    if email_alvo:
        email_alvo = str(email_alvo).strip().lower()

    current_app.logger.info(
        f"[DEBUG UPLOAD FOTO] Credenciais Resolvidas -> CPF_ALVO: '{cpf_alvo}' | EMAIL_ALVO: '{email_alvo}'"
    )

    if not cpf_alvo or not email_alvo:
        current_app.logger.error("[DEBUG UPLOAD FOTO] Falha: CPF ou E-mail estão nulos.")
        return jsonify({
            'sucesso': False,
            'mensagem': 'Não foi possível identificar as credenciais (CPF/E-mail) do cliente.'
        }), 400

    # ==========================================================
    # 4. DIAGNÓSTICO: Buscar TODOS os vínculos com o mesmo CPF
    # ==========================================================
    todos_vinculos_cpf = ModVinculoModulo.query.filter_by(
        modulo_slug='agenda',
        cpf_hash=cpf_alvo
    ).all()

    current_app.logger.info(
        f"[DEBUG UPLOAD FOTO] Total de vínculos na Agenda com o CPF '{cpf_alvo}': {len(todos_vinculos_cpf)}")
    for idx, v in enumerate(todos_vinculos_cpf, start=1):
        # Alterado de "└─" para "[+]" para previne UnicodeEncodeError no Windows CP1252
        current_app.logger.info(
            f"   [+] Vínculo #{idx} [ID: {v.id}] | "
            f"email_customizado: '{v.email_customizado}' | "
            f"local_id: {getattr(v, 'local_id', None)} | "
            f"foto_url atual: '{v.foto_url}'"
        )

    # ==========================================================
    # 5. Busca Exata com Case-Insensitive (func.lower)
    # ==========================================================
    vinculo = ModVinculoModulo.query.filter(
        ModVinculoModulo.modulo_slug == 'agenda',
        ModVinculoModulo.cpf_hash == cpf_alvo,
        func.lower(ModVinculoModulo.email_customizado) == email_alvo
    ).first()

    if not vinculo:
        current_app.logger.error(
            f"[DEBUG UPLOAD FOTO] NENHUM VÍNCULO ENCONTRADO para modulo_slug='agenda', "
            f"cpf_hash='{cpf_alvo}' e email_customizado='{email_alvo}'."
        )
        return jsonify({
            'sucesso': False,
            'mensagem': f'Vínculo não encontrado para o e-mail ({email_alvo}) e CPF informados.'
        }), 404

    current_app.logger.info(
        f"[DEBUG UPLOAD FOTO] Vínculo EXACT ENCONTRADO! ID: {vinculo.id} | "
        f"E-mail no banco: '{vinculo.email_customizado}' | "
        f"Foto antiga: '{vinculo.foto_url}'"
    )

    # ==========================================================
    # 6. Atualização e Persistência
    # ==========================================================
    vinculo.foto_url = caminho_relativo

    try:
        db.session.commit()
        current_app.logger.info(f"[DEBUG UPLOAD FOTO] COMMIT REALIZADO COM SUCESSO no Vínculo ID {vinculo.id}!")
    except Exception as e:
        db.session.rollback()
        current_app.logger.exception(f'[DEBUG UPLOAD FOTO] Erro ao dar commit no banco: {e}')
        return jsonify({'sucesso': False, 'mensagem': 'Erro ao salvar a foto no banco de dados.'}), 500

    # ==========================================================
    # 7. Geração da URL Glo'agend_id': agendamento.id,bal e Retorno
    # ==========================================================
    # Garante que o caminho passe limpo para a helper get_avatar_url
    # CÓDIGO CORRIGIDO:
    # Se caminho_relativo for 'uploads/avatares/perfil_...webp', remove o 'uploads/' inicial
    clean_path = caminho_relativo.replace('\\', '/').lstrip('/')
    if clean_path.startswith('uploads/'):
        clean_path = clean_path[len('uploads/'):]

    url_publica = f"/media/{clean_path}"

    current_app.logger.info(f"[DEBUG UPLOAD FOTO] URL gerada: '{url_publica}'. Finalizando com sucesso.")

    return jsonify({
        'sucesso': True,
        'mensagem': 'Foto atualizada com sucesso!',
        'foto_url': url_publica
    })


@agenda_bp.route('/catalogo', methods=['GET'])
@login_required
def catalogo_servicos():
    """
    📌 BUSCA INTELIGENTE DE ESTABELECIMENTOS (HUB COMERCIAL)
    --------------------------------------------------------------------------------------
    Governança: Validação rigorosa baseada exclusivamente no status operacional do Local
    e na vigência do módulo ativo na ModEmpresaModulo.
    """
    termo_busca = request.args.get('q', '').strip()
    categoria_id = request.args.get('categoria', type=int)
    lista_empresas = []
    agora_utc = datetime.now(timezone.utc)

    # ----------------------------------------------------------------------------------
    # 0. SUBCONSULTA MESTRE: FONTE DA VERDADE (ModEmpresaModulo)
    # ----------------------------------------------------------------------------------
    filtros_modulo = [
        ModEmpresaModulo.empresa_id == EseEmpresa.id,
        ModEmpresaModulo.ativo == True,
        or_(
            ModEmpresaModulo.data_vencimento.is_(None),
            ModEmpresaModulo.data_vencimento >= agora_utc
        )
    ]
    if hasattr(ModEmpresaModulo, 'modulo_slug'):
        filtros_modulo.append(ModEmpresaModulo.modulo_slug == 'agenda')
    elif hasattr(ModEmpresaModulo, 'modulo'):
        filtros_modulo.append(ModEmpresaModulo.modulo == 'agenda')

    subq_modulo_ativo = db.session.query(ModEmpresaModulo.id).filter(
        *filtros_modulo
    ).correlate(EseEmpresa).exists()

    # ----------------------------------------------------------------------------------
    # 1. CATEGORIAS DE EMPRESAS PARA FILTRAGEM (PÍLULAS)
    # ----------------------------------------------------------------------------------
    categorias = []
    try:
        categorias = (
            Taxonomia.query.join(EseEmpresa, EseEmpresa.categoria == Taxonomia.id)
            .join(Local, EseEmpresa.local_id == Local.id)
            .filter(
                or_(
                    Local.status_operacional == "ativo",
                    Local.status_operacional == "verificado",
                ),
                EseEmpresa.nome.isnot(None),
                EseEmpresa.slug.isnot(None),
                EseEmpresa.categoria.isnot(None),
                subq_modulo_ativo  # 🚦 A única fonte de verdade para liberação comercial
            )
            .group_by(Taxonomia.id)
            .order_by(Taxonomia.nome.asc())
            .all()
        )
    except Exception as e:
        print(f"DEBUG CATALOGO: Erro ao carregar categorias -> {e}")

    # ----------------------------------------------------------------------------------
    # 2. QUERY BASE CENTRALIZADA NA ESE_EMPRESA
    # ----------------------------------------------------------------------------------
    aliased_servico = aliased(Taxonomia)

    query = (
        db.session.query(EseEmpresa)
        .join(Local, EseEmpresa.local_id == Local.id)
        .outerjoin(Taxonomia, EseEmpresa.categoria == Taxonomia.id)
        .outerjoin(EseServicoOferecido, EseServicoOferecido.empresa_id == EseEmpresa.id)
        .outerjoin(aliased_servico, EseServicoOferecido.taxonomia_id == aliased_servico.id)
        .filter(
            or_(
                Local.status_operacional == "ativo",
                Local.status_operacional == "verificado",
            ),
            EseEmpresa.local_id.isnot(None),
            EseEmpresa.nome.isnot(None),
            EseEmpresa.slug.isnot(None),
            EseEmpresa.categoria.isnot(None),
            subq_modulo_ativo  # 🚦 Governado estritamente pelo Semáforo de Módulos
        )
    )

    # ----------------------------------------------------------------------------------
    # 3. FILTRAGEM MULTICAMADA
    # ----------------------------------------------------------------------------------
    if termo_busca:
        subq_servicos = (
            db.session.query(EseServicoOferecido.empresa_id)
            .join(Taxonomia, EseServicoOferecido.taxonomia_id == Taxonomia.id)
            .filter(
                or_(
                    Taxonomia.nome.ilike(f"%{termo_busca}%"),
                    EseServicoOferecido.descricao_servico.ilike(f"%{termo_busca}%")
                )
            )
        )

        query = query.filter(
            or_(
                EseEmpresa.nome.ilike(f"%{termo_busca}%"),
                Taxonomia.nome.ilike(f"%{termo_busca}%"),
                EseEmpresa.id.in_(subq_servicos)
            )
        )

    if categoria_id:
        query = query.filter(EseEmpresa.categoria == categoria_id)

    # ----------------------------------------------------------------------------------
    # 4. EXECUÇÃO DA BUSCA E MONTAGEM DO RETORNO
    # ----------------------------------------------------------------------------------
    try:
        empresas_resultado = (
            query.options(
                joinedload(EseEmpresa.categoria_rel),
                joinedload(EseEmpresa.local_fisico)
            )
            .distinct()
            .order_by(EseEmpresa.nome.asc())
            .all()
        )

        for emp in empresas_resultado:
            lista_empresas.append({
                'id': emp.id,
                'nome': emp.nome,
                'slug': emp.slug,
                'logomarca_url': emp.url_logomarca,
                'fachada': emp.fachada,
                'categoria_nome': emp.categoria_rel.nome if emp.categoria_rel else 'Estabelecimento',
                'endereco': f"{emp.local_fisico.logradouro}, {emp.local_fisico.numero}" if emp.local_fisico else "Atendimento Digital/Local",
                'bairro': emp.local_fisico.bairro if emp.local_fisico and emp.local_fisico.bairro else "",
                'cidade': emp.local_fisico.cidade if emp.local_fisico and emp.local_fisico.cidade else "",
                'estado': emp.local_fisico.estado if emp.local_fisico and emp.local_fisico.estado else "",
                'cor_primaria': emp.cor_primaria or "#111827"
            })
    except Exception as e:
        print(f"DEBUG CATALOGO: Erro ao carregar empresas -> {e}")

    return render_template(
        'agenda/catalogo.html',
        categorias=categorias,
        empresas=lista_empresas,
        termo_busca=termo_busca,
        categoria_selecionada=categoria_id
    )

@agenda_bp.route('/meus-agendamentos', methods=['GET'])
@login_required
def meus_agendamentos():
    """
    📌 TELA DE GERENCIAMENTO DE AGENDAMENTOS DO CLIENTE
    """
    from datetime import datetime, timedelta

    if isinstance(current_user, ModCadastroCliente):
        cadastro_cliente = current_user
    else:
        cadastro_cliente = ModCadastroCliente.query.filter_by(usuario_id=current_user.id).first()
        if not cadastro_cliente and hasattr(current_user, 'cliente'):
            cadastro_cliente = current_user.cliente

    agora = obter_hora_local()
    agora_comparacao = agora.replace(tzinfo=None) if hasattr(agora, 'tzinfo') and agora.tzinfo else agora

    proximos_agendamentos = []
    historico_agendamentos = []

    if cadastro_cliente:
        # Busca básica com eager loading das empresas e serviços
        proximos_agendamentos = (
            AghAgendamento.query.options(
                joinedload(AghAgendamento.empresa),
                selectinload(AghAgendamento.itens).joinedload(AghAgendamentoItem.servico)
            )
            .filter(AghAgendamento.cliente_id == cadastro_cliente.id)
            .filter(
                AghAgendamento.status.in_(
                    ['pendente', 'agendado', 'confirmado', 'aguardando', 'em_atendimento', 'reagendamento_pendente'])
            )
            .order_by(AghAgendamento.data_hora_inicio.asc())
            .all()
        )

        proximos_agendamentos = [
            ag for ag in proximos_agendamentos
            if ag.data_hora_inicio and (ag.data_hora_inicio.replace(tzinfo=None) >= agora_comparacao)
        ]

        historico_agendamentos = (
            AghAgendamento.query.options(
                joinedload(AghAgendamento.empresa),
                selectinload(AghAgendamento.itens).joinedload(AghAgendamentoItem.servico)
            )
            .filter(AghAgendamento.cliente_id == cadastro_cliente.id)
            .filter(
                or_(
                    AghAgendamento.data_hora_inicio < agora_comparacao,
                    AghAgendamento.status.in_(['cancelado', 'concluido', 'finalizado', 'ausente_pendente'])
                )
            )
            .order_by(AghAgendamento.data_hora_inicio.desc())
            .limit(20)
            .all()
        )

        # -------------------------------------------------------------------------
        # MAPEAMENTO DE MODEL INSTANCES DE COLABORADORES
        # -------------------------------------------------------------------------
        todos_agendamentos = proximos_agendamentos + historico_agendamentos
        id_colaboradores = set()

        for ag in todos_agendamentos:
            for item in ag.itens:
                # Tenta capturar o identificador em qualquer um dos campos do item
                val = (
                        getattr(item, 'colaborador_id_contrato', None) or
                        getattr(item, 'profissional_contrato_id', None) or
                        getattr(item, 'profissional_id', None) or
                        getattr(item, 'profissional_contrato', None)
                )
                if val:
                    id_colaboradores.add(str(val))

        mapa_colaboradores = {}
        if id_colaboradores:
            # Converte IDs numéricos válidos
            ids_numericos = [int(i) for i in id_colaboradores if i.isdigit()]

            filtros = []
            if ids_numericos:
                filtros.append(ColaboradorContrato.id.in_(ids_numericos))
            filtros.append(ColaboradorContrato.id_cadastro_cliente.in_(list(id_colaboradores)))

            contratos_db = ColaboradorContrato.query.filter(or_(*filtros)).all()
            for c in contratos_db:
                mapa_colaboradores[str(c.id)] = c
                if getattr(c, 'id_cadastro_cliente', None):
                    mapa_colaboradores[str(c.id_cadastro_cliente)] = c

        # Vincula o objeto ColaboradorContrato real de volta ao item
        for ag in todos_agendamentos:
            for item in ag.itens:
                val = str(
                    getattr(item, 'colaborador_id_contrato', None) or
                    getattr(item, 'profissional_contrato_id', None) or
                    getattr(item, 'profissional_id', None) or
                    getattr(item, 'profissional_contrato', None) or ''
                )
                item.colaborador_obj = mapa_colaboradores.get(val)

    return render_template(
        'agenda/meus_agendamentos.html',
        agendamentos=proximos_agendamentos,
        proximos=proximos_agendamentos,
        historico=historico_agendamentos,
        cliente=cadastro_cliente,
        agora=agora_comparacao,
        timedelta=timedelta
    )


@agenda_bp.route(
    '/agendamento/<int:agendamento_id>/cancelar', methods=['POST']
)
def cancelar_agendamento(agendamento_id):
  # Eager loading para carregar o agendamento junto com seus itens em consulta única
  agendamento = (
      AghAgendamento.query.options(selectinload(AghAgendamento.itens))
      .filter_by(id=agendamento_id)
      .first()
  )

  if not agendamento:
    return (
        jsonify({'sucesso': False, 'mensagem': 'Agendamento não encontrado.'}),
        404,
    )

  # 1. Identificação do Cliente Logado
  id_cliente_logado = None
  if hasattr(current_user, 'cliente') and current_user.cliente:
    id_cliente_logado = current_user.cliente.id
  elif isinstance(current_user, ModCadastroCliente):
    id_cliente_logado = current_user.id
  else:
    cliente_obj = ModCadastroCliente.query.filter_by(
        usuario_id=current_user.id
    ).first()
    if cliente_obj:
      id_cliente_logado = cliente_obj.id

  is_cliente = (id_cliente_logado is not None) and (
      agendamento.cliente_id == id_cliente_logado
  )

  # Validação de regras/funções administrativas
  has_role_func = getattr(current_user, 'has_role', lambda r: False)
  is_admin_ou_staff = any(
      has_role_func(role) for role in ['admin', 'gestor', 'colaborador']
  )

  if not (is_cliente or is_admin_ou_staff):
    return (
        jsonify({
            'sucesso': False,
            'mensagem': 'Você não tem permissão para cancelar este agendamento.',
        }),
        403,
    )

  if agendamento.status == 'cancelado':
    return (
        jsonify({
            'sucesso': False,
            'mensagem': 'Este agendamento já se encontra cancelado.',
        }),
        400,
    )

  # Horário local padronizado
  agora_local = (
      obter_hora_local().replace(tzinfo=None)
      if 'obter_hora_local' in globals()
      else datetime.now()
  )

  # 2. Validação Temporal para Clientes
  if is_cliente:
    if agora_local >= agendamento.data_hora_inicio:
      return (
          jsonify({
              'sucesso': False,
              'mensagem': (
                  'Não é possível cancelar um agendamento cujo horário já'
                  ' passou.'
              ),
          }),
          400,
      )

    horas_limite = (
        getattr(agendamento.empresa, 'horas_limite_cancelamento', 2) or 2
    )
    limite_cancelamento = agendamento.data_hora_inicio - timedelta(
        hours=horas_limite
    )

    if agora_local > limite_cancelamento:
      return (
          jsonify({
              'sucesso': False,
              'mensagem': (
                  'Cancelamento direto permitido apenas com até'
                  f' {horas_limite}h de antecedência. Entre em contato com o'
                  ' estabelecimento.'
              ),
          }),
          400,
      )

  data = request.get_json() or {}
  motivo_cat = data.get('motivo_categoria', 'desistencia')
  motivo_det = data.get('motivo_detalhado', '').strip()

  try:
    data_cancelamento = (
        obter_hora_local().replace(tzinfo=None)
        if 'obter_hora_local' in globals()
        else datetime.now()
    )

    # 3. Atualiza Agendamento Principal
    agendamento.status = 'cancelado'
    agendamento.atualizado_em = data_cancelamento

    # 4. Tratativa dos Itens
    for item in agendamento.itens:
      item.status = 'cancelado'
      if hasattr(item, 'atualizado_em'):
        item.atualizado_em = data_cancelamento

    # 5. Define Origem
    if is_cliente:
      origem = 'cliente'
    elif has_role_func('gestor') or has_role_func('admin'):
      origem = 'gestor'
    else:
      origem = 'colaborador'

    valor_pago = getattr(agendamento, 'valor_pago', 0.00) or 0.00
    requer_reembolso = valor_pago > 0

    # 6. Grava Registro em AghCancelamento
    novo_cancelamento = AghCancelamento(
        agendamento_id=agendamento.id,
        empresa_id=agendamento.empresa_id,
        solicitante_id=str(current_user.id),
        origem_solicitacao=origem,
        motivo_categoria=motivo_cat,
        motivo_detalhado=motivo_det,
        valor_pago_momento=valor_pago,
        requer_ressarcimento=requer_reembolso,
        status_ressarcimento=(
            'pendente' if requer_reembolso else 'nao_aplicavel'
        ),
        solicitado_em=data_cancelamento,
        criado_em=data_cancelamento,
    )
    db.session.add(novo_cancelamento)

    # 7. Grava Evento no Histórico de Presença (Prontuário/Score do Cliente)
    historico_cancelamento = AghHistoricoPresenca(
        estabelecimento_id=agendamento.empresa_id,
        cliente_id=agendamento.cliente_id,
        agendamento_id=agendamento.id,
        tipo_evento=(
            'cancelamento_cliente'
            if origem == 'cliente'
            else 'cancelamento_estabelecimento'
        ),
        data_hora_agendada=agendamento.data_hora_inicio,
        data_hora_evento=data_cancelamento,
        desvio_minutos=0,
        motivo=f'Categoria: {motivo_cat} | Detalhes: {motivo_det or "Não informado"}',
    )
    db.session.add(historico_cancelamento)

    # Commit Atômico Único
    db.session.commit()

    return (
        jsonify({
            'sucesso': True,
            'mensagem': (
                'Agendamento e seus serviços associados foram cancelados com'
                ' sucesso.'
            ),
        }),
        200,
    )

  except Exception as e:
    db.session.rollback()
    return (
        jsonify({
            'sucesso': False,
            'mensagem': f'Erro ao processar cancelamento: {str(e)}',
        }),
        500,
    )


# =============================================================================
# 🛠️ FUNÇÕES AUXILIARES (HELPERS)
# =============================================================================

def _extrair_ids_servicos(dados, request_args) -> list[int]:
    """
    Extrai e sanitiza os IDs de serviços a partir dos campos do form, JSON ou querystring.
    """
    servico_ids_raw = (
            dados.get('servico_ids')
            or request_args.get('servicos')
            or request_args.get('servico_id')
            or ''
    )
    if isinstance(servico_ids_raw, list):
        return [int(x) for x in servico_ids_raw if str(x).isdigit()]

    return [
        int(x.strip())
        for x in str(servico_ids_raw).split(',')
        if x.strip().isdigit()
    ]


def _formatar_duracao(minutos: int) -> str:
    """
    Retorna a duração em minutos formatada de forma amigável (ex: '1h 15 min' ou '45 min').
    """
    if minutos >= 60:
        horas = minutos // 60
        mins = minutos % 60
        return f"{horas}h {mins} min" if mins > 0 else f"{horas}h"
    if minutos > 0:
        return f"{minutos} min"
    return "30 min"


# =============================================================================
# 📌 ROTA PRINCIPAL DE AGENDAMENTO E REAGENDAMENTO
# =============================================================================

TZ_SP = ZoneInfo('America/Sao_Paulo')


# =============================================================================
# 🛠️ HELPERS AUXILIARES DE RESPOSTA E SESSÃO
# =============================================================================

def _obter_ou_criar_sessao_cliente() -> tuple[str | None, str]:
    """Retorna a dupla (cliente_id, session_token)."""
    cliente_id = str(current_user.id) if current_user.is_authenticated else None
    session_token = session.get('agendamento_session_token')

    if not cliente_id and not session_token:
        session_token = secrets.token_hex(16)
        session['agendamento_session_token'] = session_token

    return cliente_id, session_token


def _resposta_erro(mensagem: str, status_code: int, slug_empresa: str, reagendar_id: int | None = None,
                   categoria_flash: str = 'danger'):
    """Padroniza respostas de erro adaptando-se para solicitações JSON ou HTML."""
    if request.is_json:
        return jsonify({'status': 'erro', 'mensagem': mensagem}), status_code
    flash(mensagem, categoria_flash)
    return redirect(url_for('agenda.agendar', slug_empresa=slug_empresa, reagendar_id=reagendar_id))


def _obter_rascunho_ativo(empresa_id: int, cliente_id: str | None, session_token: str):
    """Localiza o rascunho de agendamento ativo."""
    q_rascunho = AghAgendamentoRascunho.query.filter_by(
        empresa_id=empresa_id,
        status='servicos_selecionados'
    )
    if cliente_id:
        q_rascunho = q_rascunho.filter_by(cliente_id=cliente_id)
    else:
        q_rascunho = q_rascunho.filter_by(session_token=session_token)

    return q_rascunho.order_by(AghAgendamentoRascunho.atualizado_em.desc()).first()

# =============================================================================
# 🧮 HELPERS DE REGRAS DE NEGÓCIO (VERSÃO ENXUTA)
# =============================================================================

def _avaliar_prazo_reagendamento(agendamento_original):
    """Calcula horas de antecedência e limite de expiração."""
    if not agendamento_original or not agendamento_original.data_hora_inicio:
        return None, None

    orig_dt = agendamento_original.data_hora_inicio
    orig_dt = orig_dt.replace(tzinfo=TZ_SP) if orig_dt.tzinfo is None else orig_dt
    horas_antecedencia = (orig_dt - datetime.now(TZ_SP)).total_seconds() / 3600.0

    # Antecedência < 2h: trava expiração em 7 dias a partir da data original
    data_expiracao = (orig_dt + timedelta(days=7)) if horas_antecedencia < 2.0 else None
    return horas_antecedencia, data_expiracao


def _calcular_duracao_total(rascunho=None, agendamento_original=None, dados=None, args=None):
    # INICIALIZAÇÃO OBRIGATÓRIA NA LINHA 1 DA FUNÇÃO
    servico_ids = []

    if dados:
        raw_servicos = dados.get('servico_ids') or dados.get('servicos') or dados.get('servico_id')
        if raw_servicos:
            if isinstance(raw_servicos, str):
                servico_ids = [int(x.strip()) for x in raw_servicos.split(',') if x.strip().isdigit()]
            elif isinstance(raw_servicos, (list, set, tuple)):
                servico_ids = [int(x) for x in raw_servicos if str(x).isdigit()]
            elif isinstance(raw_servicos, int):
                servico_ids = [raw_servicos]

    if not servico_ids and rascunho and getattr(rascunho, 'itens', None):
        servico_ids = [item.servico_id for item in rascunho.itens if getattr(item, 'servico_id', None)]

    if not servico_ids and agendamento_original and getattr(agendamento_original, 'itens', None):
        servico_ids = [item.servico_id for item in agendamento_original.itens if getattr(item, 'servico_id', None)]

    if not servico_ids and args:
        raw_args = args.get('servico_ids') or args.get('servicos') or args.get('servico_id')
        if raw_args:
            servico_ids = [int(x.strip()) for x in str(raw_args).split(',') if x.strip().isdigit()]

    if not servico_ids:
        return 0

    servicos_db = AghServico.query.filter(AghServico.id.in_(servico_ids)).all()

    duracao_total = sum(
        getattr(s, 'duracao_minutos_int', 0) or getattr(s, 'duracao_minutos', 0) or 0
        for s in servicos_db
    )

    return duracao_total if duracao_total > 0 else 30


def _existe_conflito_horario(empresa_id: int, profissional_id: int, inicio_dt: datetime, fim_dt: datetime, ignorar_id: int | None = None) -> bool:
    """Verifica sobreposição de agenda para o profissional."""
    q = AghAgendamento.query.filter(
        AghAgendamento.empresa_id == empresa_id,
        AghAgendamento.profissional_id == profissional_id,
        AghAgendamento.status.in_(['confirmado', 'pendente']),
        AghAgendamento.data_hora_inicio < fim_dt,
        AghAgendamento.data_hora_fim > inicio_dt
    )
    if ignorar_id:
        q = q.filter(AghAgendamento.id != ignorar_id)

    return q.first() is not None


def _resolver_profissional_id(empresa, profissional_id: int | None, inicio_dt: datetime, fim_dt: datetime, agendamento_original) -> int | None:
    """Retorna o profissional selecionado ou o primeiro disponível na empresa."""
    if profissional_id or not getattr(empresa, 'local_id', None):
        return profissional_id

    colaboradores = ColaboradorContrato.query.filter_by(
        id_local=empresa.local_id,
        status_profissional='ativo'
    ).filter(ColaboradorContrato.data_desligamento.is_(None)).all()

    ignorar_id = agendamento_original.id if agendamento_original else None

    for colab in colaboradores:
        if not _existe_conflito_horario(empresa.id, colab.id, inicio_dt, fim_dt, ignorar_id):
            return colab.id

    return None


def _preparar_itens_para_gravar(rascunho, agendamento_original, empresa_id: int, dados, req_args) -> list[dict]:
    """Normaliza a lista de itens de serviço a serem vinculados ao novo agendamento."""
    itens = []

    if rascunho and rascunho.itens:
        for item in rascunho.itens:
            raw_dur = getattr(item, 'duracao_minutos', None)
            if not raw_dur and item.servico_id:
                srv = EseServicoOferecido.query.get(item.servico_id)
                if srv:
                    raw_dur = getattr(srv, 'duracao_minutos', None) or getattr(srv, 'tempo_duracao', None)

            itens.append({
                'servico_id': item.servico_id,
                'preco_unitario': item.preco_unitario or 0.00,
                'duracao_minutos': converter_duracao_para_minutos(raw_dur)
            })

    elif agendamento_original and agendamento_original.itens:
        for item in agendamento_original.itens:
            itens.append({
                'servico_id': item.servico_id,
                'preco_unitario': item.preco_unitario or 0.00,
                'duracao_minutos': item.duracao_minutos
            })

    else:
        s_ids = _extrair_ids_servicos(dados, req_args)
        if s_ids:
            servicos = EseServicoOferecido.query.filter(EseServicoOferecido.id.in_(s_ids)).all()
            for srv in servicos:
                raw_dur = getattr(srv, 'duracao_minutos', None) or getattr(srv, 'tempo_duracao', None)
                preco_obj = EseServicoPreco.query.filter_by(empresa_id=empresa_id,
                                                            taxonomia_id=srv.taxonomia_id).first()
                preco_val = float(preco_obj.novo_valor) if (preco_obj and preco_obj.novo_valor) else 0.00

                itens.append({
                    'servico_id': srv.id,
                    'preco_unitario': preco_val,
                    'duracao_minutos': converter_duracao_para_minutos(raw_dur)
                })

    return itens


# 💡 Certifique-se de importar a função da sua camada de serviço de agendamentos:
from feedin.modules.agenda.services.agendamento_service import obter_colaboradores_e_horarios_disponiveis

# =============================================================================
# 🎯 FUNÇÃO AUXILIAR DE ALOCAÇÃO MULTI-PROFISSIONAL
# (Coloque esta função logo acima do controller do agendar)
# =============================================================================
from datetime import datetime, timedelta, time


from datetime import datetime, timedelta
from sqlalchemy import or_, and_, func

def _atribuir_profissionais_e_horarios(empresa_id, objs_servicos, data_inicio_base, ignorar_agendamento_id=None, profissional_id_forcado=None):
    """
    Calcula a sequência de horários e aloca especialistas habilitados para cada item do agendamento,
    respeitando o profissional forçado/selecionado, caso informado.
    """

    def _extrair_minutos(servico_obj):
        val = getattr(servico_obj, 'duracao_minutos_int', None) or \
              getattr(servico_obj, 'duracao_minutos', None) or \
              getattr(servico_obj, 'tempo_duracao', None)
        if not val:
            return 30
        if isinstance(val, int) or (isinstance(val, str) and val.isdigit()):
            return int(val)
        if isinstance(val, str) and ":" in val:
            try:
                partes = val.split(":")
                return (int(partes[0]) * 60) + int(partes[1])
            except (ValueError, IndexError):
                return 30
        return 30

    itens_planejados = []
    tempo_acumulado = data_inicio_base
    duracao_total_acumulada = 0

    for idx, s_obj in enumerate(objs_servicos, start=1):
        duracao_min = _extrair_minutos(s_obj)

        horario_inicio_item = tempo_acumulado
        horario_fim_item = horario_inicio_item + timedelta(minutes=duracao_min)

        # 🎯 Repassa o profissional forçado para a função de validação/busca de aptidão
        colaborador_alocado_id = _encontrar_colaborador_apto(
            empresa_id=empresa_id,
            servico_id=s_obj.id,
            inicio_slot=horario_inicio_item,
            fim_slot=horario_fim_item,
            ignorar_agendamento_id=ignorar_agendamento_id,
            profissional_id_forcado=profissional_id_forcado
        )

        if not colaborador_alocado_id:
            nome_servico = getattr(s_obj, 'nome', None) or f"ID {s_obj.id}"
            if profissional_id_forcado:
                return None, 0, f"O profissional selecionado não está disponível ou não possui habilidade para o serviço '{nome_servico}' às {horario_inicio_item.strftime('%H:%M')}."
            return None, 0, f"Não há profissional disponível para o serviço '{nome_servico}' às {horario_inicio_item.strftime('%H:%M')}."

        itens_planejados.append({
            'servico_id': s_obj.id,
            'servico_obj': s_obj,
            'colaborador_id': colaborador_alocado_id,
            'duracao_minutos': duracao_min,
            'ordem_execucao': idx,
            'hora_inicio': horario_inicio_item,
            'hora_fim': horario_fim_item
        })

        tempo_acumulado = horario_fim_item
        duracao_total_acumulada += duracao_min

    return itens_planejados, duracao_total_acumulada, None


# =============================================================================
# 🚀 CONTROLLER PRINCIPAL (REFATORADA - SUPORTE A UUID EM COLABORADOR_ID_CONTRATO)
# =============================================================================
from datetime import datetime, timedelta
from flask import request, jsonify, flash, redirect, url_for, render_template, current_app
from sqlalchemy.orm import joinedload


# =============================================================================
# HELPERS PRIVADOS DE SUPORTE
# =============================================================================

def _obter_int_dict(dicionario, chave):
    val = dicionario.get(chave)
    return int(val) if val is not None and str(val).isdigit() else None


def _obter_str_dict(dicionario, chave):
    val = dicionario.get(chave)
    return str(val).strip() if val is not None and str(val).strip() else None


def _normalizar_uuid_colaborador(val):
    if val is None:
        return None
    val_str = str(val).strip()
    return None if val_str in ('', 'None', 'null', '0', 'undefined') else val_str


def _extrair_ids(val):
    ids = []
    if isinstance(val, list):
        for item in val:
            ids.extend(_extrair_ids(item))
    elif isinstance(val, str):
        for x in val.split(','):
            x_clean = x.strip()
            if x_clean.isdigit():
                ids.append(int(x_clean))
    elif isinstance(val, int):
        ids.append(val)
    return ids


def _enviar_notificacao_segura(**kwargs):
    """Helper genérico e resiliente para disparar notificações no sistema."""
    try:
        # Chame aqui seu serviço central de notificação, ex: servico_notificacao.notificar(**kwargs)
        pass
    except Exception as ex_notif:
        current_app.logger.error(f"Erro ao enviar notificação: {str(ex_notif)}")


def _notificar_partes_envolvidas(empresa, agendamento, destinatarios_colaboradores, cliente_id, beneficiario_id):
    """Dispara as notificações para profissionais, cliente e equipe técnica."""
    # 1. Notificação aos Colaboradores Envolvidos
    for prof_id in destinatarios_colaboradores:
        _enviar_notificacao_segura(
            empresa_id=empresa.id,
            destinatario_id=prof_id,
            papel_destinatario='colaborador',
            agendamento_id=agendamento.id,
            titulo="Novo Agendamento Confirmado",
            mensagem=f"Você recebeu um novo agendamento para {agendamento.data_hora_inicio.strftime('%d/%m/%Y às %H:%M')}.",
            tipo_evento="agendamento_confirmado",
            nivel="info"
        )

    # 2. Notificação ao Cliente
    if cliente_id:
        nome_empresa = getattr(empresa, 'nome_fantasia', None) or getattr(empresa, 'razao_social', 'Empresa')
        data_fmt = agendamento.data_hora_inicio.strftime('%d/%m/%Y')
        hora_fmt = agendamento.data_hora_inicio.strftime('%H:%M')

        _enviar_notificacao_segura(
            empresa_id=empresa.id,
            destinatario_id=str(cliente_id).strip(),
            papel_destinatario='cliente',
            agendamento_id=agendamento.id,
            beneficiario_id=beneficiario_id,
            titulo="Agendamento Confirmado!",
            mensagem=f"Seu atendimento na empresa {nome_empresa} foi agendado para {data_fmt} às {hora_fmt}.",
            tipo_evento="agendamento_confirmado",
            nivel="info"
        )

    # 3. Notificação Técnica Multi-Especialista
    if destinatarios_colaboradores:
        colaboradores_notif = ColaboradorContrato.query.options(
            joinedload(ColaboradorContrato.cadastro_modulo)
        ).filter(ColaboradorContrato.id.in_(list(destinatarios_colaboradores))).all()

        for colab in colaboradores_notif:
            destinatario_uuid = _normalizar_uuid_colaborador(
                getattr(colab, 'id_contrato', None) or
                getattr(colab, 'uuid', None) or
                getattr(colab, 'usuario_id', None) or
                (colab.cadastro_modulo.id if getattr(colab, 'cadastro_modulo', None) else None)
            )
            if destinatario_uuid:
                _enviar_notificacao_segura(
                    empresa_id=empresa.id,
                    destinatario_id=destinatario_uuid,
                    papel_destinatario='colaborador',
                    agendamento_id=agendamento.id,
                    titulo="Novo Agendamento Multi-Especialista",
                    mensagem=f"Você foi alocado no agendamento #{agendamento.id}. Acesse o painel operacional para validar a sequência técnica.",
                    tipo_evento="ajuste_sequencia_pendente",
                    nivel="warning"
                )


# =============================================================================
# LÓGICA DE PROCESSAMENTO DO POST
# =============================================================================

def _processar_post_agendamento(empresa, cliente_id, session_token, agendamento_original, horas_antecedencia,
                                dados_post, reagendar_id):
    rascunho = _obter_rascunho_ativo(empresa.id, cliente_id, session_token)

    print("\n--------------------------------------------------")
    print(f"DEBUG POST - request.form: {request.form}")
    print(f"DEBUG POST - dados_post: {dados_post}")
    print("--------------------------------------------------\n")

    # -------------------------------------------------------------------------
    # 🛡️ CAPTURA E VALIDAÇÃO ESTRITA DE SEGURANÇA DO BENEFICIÁRIO
    # -------------------------------------------------------------------------
    raw_ben = (
        _obter_int_dict(dados_post, 'beneficiario_id') or
        request.form.get('beneficiario_id') or
        dados_post.get('beneficiario_id') or
        (getattr(rascunho, 'beneficiario_id', None) if rascunho else None)
    )

    beneficiario_id_validado = None

    if raw_ben and str(raw_ben).isdigit():
        ben_id_candidate = int(raw_ben)
        if ben_id_candidate > 0:
            # 🔒 Validação de pertencimento: verifica se o beneficiário pertence ao cliente titular logado
            pertence_ao_cliente = ClienteBeneficiario.query.filter_by(
                id=ben_id_candidate,
                cliente_id=cliente_id,
                ativo=True
            ).first() if 'ClienteBeneficiario' in globals() else True

            if pertence_ao_cliente:
                beneficiario_id_validado = ben_id_candidate
            else:
                print(f"⚠️ [SEGURANÇA] Tentativa de agendamento com beneficiario_id {ben_id_candidate} inválido para o cliente {cliente_id}!")
                return _resposta_erro('Beneficiário selecionado é inválido ou não pertence à sua conta.', 403, empresa.slug, reagendar_id, 'danger')

    str_data = dados_post.get('data_agendamento') or dados_post.get('data') or (
        rascunho.data_agendamento if rascunho else None)
    str_horario = dados_post.get('horario_agendamento') or dados_post.get('horario') or (
        rascunho.horario_agendamento if rascunho else None)

    if not str_data or not str_horario:
        return _resposta_erro('Por favor, selecione uma data e horário válidos.', 400, empresa.slug, reagendar_id,
                              'warning')

    try:
        if '/' in str_data:
            inicio_naive = datetime.strptime(f"{str_data} {str_horario}", "%d/%m/%Y %H:%M")
        else:
            inicio_naive = datetime.strptime(f"{str_data} {str_horario}", "%Y-%m-%d %H:%M")
    except ValueError:
        try:
            inicio_naive = datetime.strptime(f"{str_data} {str_horario}:00", "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return _resposta_erro('Formato de data ou horário inválido.', 400, empresa.slug, reagendar_id)

    inicio_dt = inicio_naive.replace(tzinfo=TZ_SP)
    agora_sp = datetime.now(TZ_SP)

    if agendamento_original:
        orig_dt = agendamento_original.data_hora_inicio
        orig_dt = orig_dt.replace(tzinfo=TZ_SP) if orig_dt.tzinfo is None else orig_dt
        horas_antecedencia = (orig_dt - agora_sp).total_seconds() / 3600.0
        expira_em_dt = inicio_dt + timedelta(days=30) if horas_antecedencia >= 2.0 else agora_sp + timedelta(days=7)
    else:
        expira_em_dt = inicio_dt + timedelta(days=30)

    # Identificação de Serviços
    servicos_post_ids = _extrair_ids(
        dados_post.get('servico_ids[]') or dados_post.get('servico_ids') or
        dados_post.get('servico_id') or dados_post.get('servicos')
    )
    rascunho_ids = [item.servico_id for item in rascunho.itens] if (
            rascunho and getattr(rascunho, 'itens', None)) else []

    orig_ids = []
    if agendamento_original:
        itens_orig = getattr(agendamento_original, 'itens', None)
        if itens_orig:
            lista_orig = itens_orig.all() if hasattr(itens_orig, 'all') else itens_orig
            orig_ids = [getattr(item, 'servico_id', None) for item in lista_orig if getattr(item, 'servico_id', None)]

    ids_finais_servicos = list(dict.fromkeys(servicos_post_ids + rascunho_ids + orig_ids))
    objs_servicos = EseServicoOferecido.query.filter(
        EseServicoOferecido.empresa_id == empresa.id,
        EseServicoOferecido.id.in_(ids_finais_servicos)
    ).all() if ids_finais_servicos else []

    if not objs_servicos:
        return _resposta_erro('Nenhum serviço válido foi selecionado.', 400, empresa.slug, reagendar_id)

    # Profissional Pretendido
    profissional_orig_id = None
    if agendamento_original:
        itens_orig_list = agendamento_original.itens.all() if hasattr(agendamento_original.itens,
                                                                      'all') else agendamento_original.itens
        if itens_orig_list:
            profissional_orig_id = _normalizar_uuid_colaborador(
                getattr(itens_orig_list[0], 'colaborador_id_contrato', None))

    colab_post_val = (
            _obter_str_dict(dados_post, 'colaborador_id_contrato') or
            _obter_str_dict(dados_post, 'profissional_id') or
            _obter_str_dict(dados_post, 'colaborador_id')
    )
    rascunho_colab = getattr(rascunho, 'colaborador_id', None) if rascunho else None

    profissional_pretendido_id = (
            _normalizar_uuid_colaborador(colab_post_val) or
            _normalizar_uuid_colaborador(rascunho_colab) or
            profissional_orig_id
    )

    # Alocação
    ignorar_id = agendamento_original.id if agendamento_original else None
    try:
        itens_planejados, duracao_total, erro_alocacao = _atribuir_profissionais_e_horarios(
            empresa_id=empresa.id,
            objs_servicos=objs_servicos,
            data_inicio_base=inicio_dt,
            ignorar_agendamento_id=ignorar_id,
            profissional_id_forcado=profissional_pretendido_id
        )
    except TypeError:
        itens_planejados, duracao_total, erro_alocacao = _atribuir_profissionais_e_horarios(
            empresa_id=empresa.id,
            objs_servicos=objs_servicos,
            data_inicio_base=inicio_dt,
            ignorar_agendamento_id=ignorar_id
        )

    if erro_alocacao:
        return _resposta_erro(erro_alocacao, 409, empresa.slug, reagendar_id, 'warning')

    fim_dt = inicio_dt + timedelta(minutes=duracao_total)

    # Cálculo do Preço Total
    precos_db = EseServicoPreco.query.filter(EseServicoPreco.empresa_id == empresa.id,
                                             EseServicoPreco.novo_valor > 0).all()
    mapa_precos_post = {p.taxonomia_id: float(p.novo_valor) for p in precos_db}

    valor_total_calculado = 0.0
    for item in itens_planejados:
        tax_id = getattr(item['servico_obj'], 'taxonomia_id', None)
        preco_item = mapa_precos_post.get(tax_id, 0.0) if tax_id else 0.0
        if preco_item == 0.0:
            preco_item = float(
                getattr(item['servico_obj'], 'preco', 0.0) or getattr(item['servico_obj'], 'valor', 0.0) or 0.0)
        item['preco_unitario'] = preco_item
        valor_total_calculado += preco_item

    valor_final_agendamento = valor_total_calculado if valor_total_calculado > 0 else (
        float(rascunho.valor_total) if (rascunho and getattr(rascunho, 'valor_total', None)) else (
            float(getattr(agendamento_original, 'valor_total', 0.0) or 0.0) if agendamento_original else 0.0
        )
    )

    # Transação no Banco de Dados com Verificação In-Place Blindada
    profissionais_notificar_ids = set()
    try:
        colab_item_0 = itens_planejados[0].get('colaborador_id') if itens_planejados else None
        profissional_titular_id = _normalizar_uuid_colaborador(colab_item_0) or profissional_pretendido_id

        target_cliente_id = cliente_id or (agendamento_original.cliente_id if agendamento_original else None)
        target_beneficiario_id = beneficiario_id_validado if beneficiario_id_validado is not None else (
            agendamento_original.beneficiario_id if agendamento_original else None
        )

        # 📌 BLINDAGEM: Busca o status real direto do banco para evitar dessincronização do ORM
        status_real = 'confirmado'
        if agendamento_original:
            db.session.refresh(agendamento_original)
            status_real = str(
                agendamento_original.status).strip().lower() if agendamento_original.status else 'confirmado'

        STATUS_ENCERRADOS = ['concluido', 'cancelado', 'finalizado', 'no_show_expirado', 'realizado']
        esta_em_aberto = agendamento_original and (status_real not in STATUS_ENCERRADOS)

        print(
            f"🔍 [DEBUG FINAL] Agendamento ID: {agendamento_original.id if agendamento_original else 'Novo'} | Status Real BD: '{status_real}' | Está em aberto? {esta_em_aberto}")

        if agendamento_original and esta_em_aberto:
            # 🔄 REGRA 1: Atualiza o registro existente IN-PLACE (Sem duplicar nunca)
            agendamento_original.data_hora_inicio = inicio_dt
            agendamento_original.data_hora_fim = fim_dt
            agendamento_original.valor_total = valor_final_agendamento
            agendamento_original.beneficiario_id = target_beneficiario_id
            if hasattr(agendamento_original, 'cliente_beneficiario_id'):
                agendamento_original.cliente_beneficiario_id = target_beneficiario_id
            agendamento_original.status = 'confirmado'
            agendamento_original.expira_em = expira_em_dt

            # Remove os itens antigos para recalcular com os novos
            for item_antigo in list(agendamento_original.itens):
                db.session.delete(item_antigo)
            db.session.flush()

            agendamento = agendamento_original
            print(f"✅ [SUCESSO IN-PLACE] Atualizado ID {agendamento.id} sem criar novas linhas.")
        else:
            # 🆕 REGRA 2: Cria um novo registro apenas se estivesse encerrado
            if agendamento_original:
                agendamento_original.status = 'reagendado'

            agendamento = AghAgendamento(
                empresa_id=empresa.id,
                cliente_id=target_cliente_id,
                beneficiario_id=target_beneficiario_id,
                valor_total=valor_final_agendamento,
                data_hora_inicio=inicio_dt,
                data_hora_fim=fim_dt,
                status='confirmado',
                tipo_origem='online',
                session_token=session_token,
                expira_em=expira_em_dt,
                criado_em=agora_sp
            )

            if hasattr(agendamento, 'cliente_beneficiario_id'):
                agendamento.cliente_beneficiario_id = target_beneficiario_id

            db.session.add(agendamento)
            db.session.flush()
            print(f"⚠️ [NOVO REGISTRO CRIADO] Gerado ID {agendamento.id} a partir do anterior.")

        # Registro de Reagendamento / Ocorrência
        if agendamento_original and not esta_em_aberto:
            eh_fora_do_prazo = (horas_antecedencia < 2.0) if horas_antecedencia is not None else False

            if eh_fora_do_prazo:
                antecedencia_em_minutos = int(horas_antecedencia * 60) if horas_antecedencia is not None else 0
                db.session.add(AghOcorrenciaCliente(
                    cliente_id=agendamento.cliente_id,
                    empresa_id=empresa.id,
                    agendamento_id=agendamento_original.id,
                    tipo_ocorrencia='REAGENDAMENTO_TARDIO',
                    antecedencia_minutos=antecedencia_em_minutos,
                    criado_em=agora_sp
                ))

            solic_pendente = AghSolicitacaoReagendamento.query.filter_by(
                agendamento_id=agendamento_original.id,
                status_solicitacao='pendente'
            ).first()

            if solic_pendente:
                solic_pendente.novo_agendamento_id = agendamento.id
                solic_pendente.nova_data = inicio_dt.date()
                solic_pendente.novo_horario = inicio_dt.time()
                solic_pendente.novo_profissional_id = profissional_titular_id
                solic_pendente.status_solicitacao = 'aprovada'
                solic_pendente.analisado_em = agora_sp
            else:
                db.session.add(AghSolicitacaoReagendamento(
                    agendamento_id=agendamento_original.id,
                    novo_agendamento_id=agendamento.id,
                    nova_data=inicio_dt.date(),
                    novo_horario=inicio_dt.time(),
                    novo_profissional_id=profissional_titular_id,
                    justificativa="Reagendamento efetuado via plataforma.",
                    origem='cliente',
                    fora_do_prazo=eh_fora_do_prazo,
                    status_solicitacao='aprovada',
                    analisado_em=agora_sp,
                    created_at=agora_sp
                ))

        # Itens do Agendamento
        for item in itens_planejados:
            colab_obj = item.get('colaborador_obj')
            colaborador_item_id = None

            if colab_obj and hasattr(colab_obj, 'id'):
                colaborador_item_id = str(colab_obj.id).strip()
            elif item.get('colaborador_id'):
                colaborador_item_id = str(item.get('colaborador_id')).strip()

            if not colaborador_item_id:
                colaborador_item_id = _normalizar_uuid_colaborador(profissional_titular_id)

            if colaborador_item_id:
                contrato_valido = ColaboradorContrato.query.get(
                    colaborador_item_id) or ColaboradorContrato.query.filter(
                    (ColaboradorContrato.id_cadastro_cliente == colaborador_item_id) |
                    (ColaboradorContrato.uuid_colaborador == colaborador_item_id)
                ).first()

                if contrato_valido:
                    colaborador_item_id = str(contrato_valido.id).strip()

            db.session.add(AghAgendamentoItem(
                agendamento_id=agendamento.id,
                servico_id=item['servico_id'],
                colaborador_id_contrato=colaborador_item_id,
                preco_unitario=item['preco_unitario'],
                duracao_minutos=item['duracao_minutos'],
                ordem_execucao=item['ordem_execucao'],
                data_hora_inicio=item['hora_inicio'],
                data_hora_fim=item['hora_fim'],
                status_item='pendente'
            ))

            if colaborador_item_id:
                profissionais_notificar_ids.add(colaborador_item_id)

        db.session.commit()

    except Exception as e:
        db.session.rollback()
        return _resposta_erro(f'Ocorreu um erro ao processar o agendamento: {str(e)}', 500, empresa.slug, reagendar_id)

    # Disparo de Notificações pós-commit
    _notificar_partes_envolvidas(
        empresa=empresa,
        agendamento=agendamento,
        destinatarios_colaboradores=profissionais_notificar_ids,
        cliente_id=target_cliente_id,
        beneficiario_id=target_beneficiario_id
    )

    msg_sucesso = 'Agendamento realizado com sucesso!'
    if request.is_json:
        return jsonify(
            {'status': 'sucesso', 'mensagem': msg_sucesso, 'redirect_url': url_for('agenda.meus_agendamentos')})

    flash(msg_sucesso, 'success')
    return redirect(url_for('agenda.dashboard_cliente'))

def _calcular_composicao_servicos_balcao(empresa_id, servico_ids, valor_fallback=None):
    """
    Calcula duração total e valor vigente a partir de EseServicoOferecido e EseServicoPreco.
    """
    if not servico_ids:
        return [], 0, float(valor_fallback or 0.0)

    servicos = (
        EseServicoOferecido.query.options(joinedload(EseServicoOferecido.servico_taxonomia))
        .filter(
            EseServicoOferecido.empresa_id == empresa_id,
            EseServicoOferecido.id.in_(servico_ids)
        )
        .all()
    )

    taxonomia_ids = [s.taxonomia_id for s in servicos if getattr(s, 'taxonomia_id', None)]
    mapa_precos = {}
    if taxonomia_ids:
        precos = EseServicoPreco.query.filter(
            EseServicoPreco.empresa_id == empresa_id,
            EseServicoPreco.taxonomia_id.in_(taxonomia_ids),
            EseServicoPreco.novo_valor > 0
        ).all()
        mapa_precos = {p.taxonomia_id: float(p.novo_valor) for p in precos}

    duracao_total = 0
    valor_total = 0.0

    for s in servicos:
        preco_unit = mapa_precos.get(s.taxonomia_id, 0.0)
        dur_raw = getattr(s, 'duracao_minutos', None) or getattr(s, 'tempo_duracao', None)
        dur_srv = converter_duracao_para_minutos(dur_raw) or 0

        s.preco_vigente = preco_unit
        s.duracao_minutos_int = dur_srv

        valor_total += preco_unit
        duracao_total += dur_srv

    if valor_total <= 0 and valor_fallback is not None:
        valor_total = float(valor_fallback)

    return servicos, duracao_total, valor_total


def _verificar_fechamento_data_balcao(empresa_id, data_obj):
    """
    Verifica feriado (CadastroFeriado) e exceção de calendário da empresa (EseExcecaoCalendario).
    Retorna (fechado: bool, motivo: str | None).
    """
    feriado = CadastroFeriado.query.filter_by(data=data_obj).first()
    excecao = EseExcecaoCalendario.query.filter(
        EseExcecaoCalendario.empresa_id == str(empresa_id),
        EseExcecaoCalendario.contrato_id.is_(None),
        EseExcecaoCalendario.ativo == True,
        EseExcecaoCalendario.data_inicio <= data_obj,
        EseExcecaoCalendario.data_fim >= data_obj
    ).first()

    if excecao and not excecao.trabalha:
        return True, getattr(excecao, 'motivo', None) or "Exceção de calendário sem expediente"

    if feriado and not (excecao and excecao.trabalha):
        nome_feriado = getattr(feriado, 'descricao', None) or getattr(feriado, 'nome', None) or "Feriado"
        return True, nome_feriado

    return False, None

# =============================================================================
# ROTA PRINCIPAL REFATORADA E BLINDADA
# =============================================================================
@agenda_bp.route('/<string:slug_empresa>/agendar', methods=['GET', 'POST'])
def agendar(slug_empresa: str):
    """📌 FLUXO DE AGENDAMENTO E REAGENDAMENTO MULTI-ESPECIALISTA"""

    # 🧹 Prevenção de travamentos do SQLite (Limpa transações anteriores pendentes na sessão)
    try:
        db.session.rollback()
    except Exception:
        pass

    empresa = EseEmpresa.query.filter_by(slug=slug_empresa).first_or_404()
    cliente_id, session_token = _obter_ou_criar_sessao_cliente()

    # 🔗 GARANTIA DE VÍNCULO NA PRIMEIRA INTERAÇÃO (AGENDA) - CHAR(36)
    if cliente_id:
        try:
            cliente_obj = ModCadastroCliente.query.get(cliente_id)
            if cliente_obj and cliente_obj.cpf_hash:
                vinculo_existente = EseRelacionamentoClienteEmpresa.query.filter_by(
                    empresa_id=str(empresa.id),
                    cpf_hash=cliente_obj.cpf_hash
                ).first()

                if not vinculo_existente:
                    novo_vinculo = EseRelacionamentoClienteEmpresa(
                        empresa_id=str(empresa.id),
                        cpf_hash=cliente_obj.cpf_hash,
                        origem_criacao='agenda'
                    )
                    db.session.add(novo_vinculo)
                    db.session.commit()
        except Exception as e:
            print(f"⚠️ [AGENDAR] Erro ao registrar EseRelacionamentoClienteEmpresa: {e}")

        # =========================================================================
        # 🚦 SEMÁFORO DE LIMITE DE 12 CLIENTES EM TESTE (PLANO DEGUSTAÇÃO)
        # =========================================================================
        limite_degustacao_atingido = False
        mensagem_limite_degustacao = (
            "Este estabelecimento atingiu o limite de clientes em teste no plano de degustação "
            "e não pode aceitar novos agendamentos no momento."
        )

        if cliente_id:
            try:
                cliente_uuid_str = str(cliente_id).strip()

                # Considera cliente já conhecido se houver histórico prévio na empresa
                cliente_ja_vinculado = AghAgendamento.query.filter(
                    AghAgendamento.empresa_id == empresa.id,
                    AghAgendamento.cliente_id == cliente_uuid_str
                ).first()

                if not cliente_ja_vinculado:
                    agora_utc = datetime.now(timezone.utc)
                    agora_naive_utc = agora_utc.replace(tzinfo=None)

                    mod_agenda = ModEmpresaModulo.query.filter(
                        ModEmpresaModulo.empresa_id == empresa.id,
                        ModEmpresaModulo.modulo_slug == 'agenda',
                        ModEmpresaModulo.ativo == True,
                        or_(
                            ModEmpresaModulo.data_vencimento.is_(None),
                            ModEmpresaModulo.data_vencimento >= agora_utc,
                            ModEmpresaModulo.data_vencimento >= agora_naive_utc
                        )
                    ).order_by(ModEmpresaModulo.id.desc()).first()

                    tipo_plano_raw = str(
                        getattr(mod_agenda, 'tipo_plano', None)
                        or getattr(empresa, 'plano_ativo', None)
                        or ''
                    ).strip().lower()

                    # Só é plano de degustação se explicitamente degustação/trial/free/teste
                    eh_plano_degustacao = (
                            not tipo_plano_raw
                            or tipo_plano_raw in ('degustacao', 'degustação', 'trial', 'teste', 'free', 'gratuito')
                            or 'degust' in tipo_plano_raw
                            or 'trial' in tipo_plano_raw
                    )

                    if eh_plano_degustacao:
                        total_clientes_teste = (
                                db.session.query(func.count(func.distinct(AghAgendamento.cliente_id)))
                                .filter(
                                    AghAgendamento.empresa_id == empresa.id,
                                    AghAgendamento.cliente_id.isnot(None)
                                )
                                .scalar() or 0
                        )
                        if total_clientes_teste >= 12:
                            limite_degustacao_atingido = True
            except Exception as e:
                print(f"⚠️ [AGENDAR] Aviso ao avaliar limite de degustação: {e}")
                limite_degustacao_atingido = False

        if limite_degustacao_atingido:
            try:
                disparar_alerta_renovacao_empreendedor(
                    empresa_id=empresa.id,
                    modulo_slug='agenda',
                    motivo='limite_12_clientes_teste'
                )
            except Exception as e:
                print(f"⚠️ [AGENDAR] Falha ao disparar alerta ao empreendedor: {e}")

            flash(mensagem_limite_degustacao, "warning")
            return redirect(url_for('agenda.detalhe_empresa', empresa_id=empresa.id))
    # =========================================================================

    dados_post = (request.get_json(silent=True) if request.is_json else request.form) or {}

    reagendar_id = (
            request.args.get('reagendar_id', type=int) or
            request.args.get('agendamento_id', type=int) or
            _obter_int_dict(dados_post, 'reagendar_id') or
            _obter_int_dict(dados_post, 'agendamento_id')
    )

    agendamento_original = None
    horas_antecedencia = None
    data_expiracao_calculada = None

    if reagendar_id:
        agendamento_original = AghAgendamento.query.filter_by(
            id=reagendar_id,
            empresa_id=empresa.id
        ).first()

        if agendamento_original:
            horas_antecedencia, data_expiracao_calculada = _avaliar_prazo_reagendamento(agendamento_original)

    # Execução do fluxo de Gravação (POST)
    if request.method == 'POST':
        return _processar_post_agendamento(
            empresa, cliente_id, session_token, agendamento_original,
            horas_antecedencia, dados_post, reagendar_id
        )

    # Execução do fluxo de Exibição (GET)
    rascunho = _obter_rascunho_ativo(empresa.id, cliente_id, session_token)

    # ----------------------------------------------------------------------------------
    # 🎯 CAPTURA E IDENTIFICAÇÃO DO BENEFICIÁRIO SELECIONADO (PASSO 1 / RASCUNHO)
    # ----------------------------------------------------------------------------------
    ben_raw_get = (
            request.args.get('beneficiario_id') or
            (getattr(rascunho, 'beneficiario_id', None) if rascunho else None) or
            (getattr(agendamento_original, 'beneficiario_id', None) if agendamento_original else None)
    )

    beneficiario_id_selecionado = 0
    if ben_raw_get and str(ben_raw_get).isdigit() and int(ben_raw_get) > 0:
        beneficiario_id_selecionado = int(ben_raw_get)

    servicos_oferecidos = EseServicoOferecido.query.options(
        joinedload(EseServicoOferecido.servico_taxonomia)
    ).filter_by(empresa_id=empresa.id).all()

    precos = EseServicoPreco.query.filter(
        EseServicoPreco.empresa_id == empresa.id,
        EseServicoPreco.novo_valor > 0
    ).all()
    mapa_precos = {p.taxonomia_id: float(p.novo_valor) for p in precos}

    duracoes_validas = []

    # 🛡️ Blindagem com no_autoflush para o SQLite não tentar dar UPDATE durante um GET
    with db.session.no_autoflush:
        for s in servicos_oferecidos:
            s.preco_vigente = mapa_precos.get(s.taxonomia_id, 0.0)
            s.valor = s.preco_vigente

            nome_tax = s.servico_taxonomia.nome if getattr(s, 'servico_taxonomia', None) else 'Serviço'
            setattr(s, '_descricao_exibicao', nome_tax)

            dur_raw = getattr(s, 'duracao_minutos', None) or getattr(s, 'tempo_duracao', None)
            dur_srv = converter_duracao_para_minutos(dur_raw) or 0
            s.duracao_minutos_int = dur_srv

            if s.preco_vigente > 0 and dur_srv > 0:
                duracoes_validas.append(dur_srv)

    tempo_minimo_empresa = max(min(duracoes_validas), 30) if duracoes_validas else 30

    # Definição da Data Inicial
    data_selecionada = request.args.get('data') or (
        rascunho.data_agendamento if rascunho else (
            agendamento_original.data_hora_inicio.strftime('%Y-%m-%d') if agendamento_original else datetime.now(
                TZ_SP).strftime('%Y-%m-%d')
        )
    )

    # ----------------------------------------------------------------------------------
    # 📌 VALIDAÇÃO DE FERIADOS E EXCEÇÕES NA DATA SELECIONADA
    # ----------------------------------------------------------------------------------
    empresa_fechada_hoje = False
    try:
        data_obj_checagem = datetime.strptime(data_selecionada, '%Y-%m-%d').date()

        feriado_encontrado = CadastroFeriado.query.filter_by(data=data_obj_checagem).first()

        excecao_empresa_dia = EseExcecaoCalendario.query.filter(
            EseExcecaoCalendario.empresa_id == str(empresa.id),
            EseExcecaoCalendario.contrato_id.is_(None),
            EseExcecaoCalendario.ativo == True,
            EseExcecaoCalendario.data_inicio <= data_obj_checagem,
            EseExcecaoCalendario.data_fim >= data_obj_checagem
        ).first()

        if feriado_encontrado:
            if not (excecao_empresa_dia and excecao_empresa_dia.trabalha):
                empresa_fechada_hoje = True

        if excecao_empresa_dia and not excecao_empresa_dia.trabalha:
            empresa_fechada_hoje = True

    except Exception as e:
        print(f"⚠️ [AGENDAR GET] Erro ao validar feriado/exceção: {e}")

    horario_selecionado = None if empresa_fechada_hoje else (
            request.args.get('horario') or (
        rascunho.horario_agendamento if rascunho else (
            agendamento_original.data_hora_inicio.strftime('%H:%M') if agendamento_original else None
        )
    )
    )

    # Resgates dos Serviços Selecionados
    servicos_url_ids = []
    for chave in ['servico_id', 'servico_ids', 'servicos']:
        valores = request.args.getlist(f'{chave}[]') or request.args.getlist(chave)
        for val in valores:
            if isinstance(val, str) and ',' in val:
                servicos_url_ids.extend([int(i.strip()) for i in val.split(',') if i.strip().isdigit()])
            elif str(val).isdigit():
                servicos_url_ids.append(int(val))

    servicos_rascunho_ids = [item.servico_id for item in rascunho.itens] if (
            rascunho and getattr(rascunho, 'itens', None)
    ) else []

    servicos_original_ids = []
    if agendamento_original:
        itens_rel = getattr(agendamento_original, 'itens', None)
        if itens_rel:
            lista_itens = itens_rel.all() if hasattr(itens_rel, 'all') else itens_rel
            servicos_original_ids = [int(item.servico_id) for item in lista_itens if getattr(item, 'servico_id', None)]

    todos_servicos_ids = list(dict.fromkeys(servicos_rascunho_ids + servicos_url_ids + servicos_original_ids))
    if not todos_servicos_ids and servicos_oferecidos:
        fallback_id = request.args.get('servico_id', type=int) or servicos_oferecidos[0].id
        todos_servicos_ids = [fallback_id]

    servicos_selecionados = [s for s in servicos_oferecidos if s.id in todos_servicos_ids]
    tempo_total_minutos = sum(getattr(s, 'duracao_minutos_int', 0) for s in servicos_selecionados)

    soma_selecionados = sum(float(getattr(s, 'preco_vigente', 0) or 0) for s in servicos_selecionados)
    valor_total_cobrado = soma_selecionados if soma_selecionados > 0 else (
        float(agendamento_original.valor_total) if (
                agendamento_original and getattr(agendamento_original, 'valor_total', None)
        ) else 0.0
    )

    # Análise de Colaboradores Habilitados
    sets_colaboradores = []
    for srv in servicos_selecionados:
        habs = getattr(srv, 'colaboradores_habilitados', None) or getattr(srv, 'colaboradores', None) or []
        lista_habs = habs.all() if hasattr(habs, 'all') else habs
        ids_hab = {
            _normalizar_uuid_colaborador(c.id) for c in lista_habs
            if getattr(c, 'status_profissional', 'ativo') == 'ativo'
               and getattr(c, 'data_desligamento', None) is None
               and _normalizar_uuid_colaborador(c.id) is not None
        }
        sets_colaboradores.append(ids_hab)

    colaboradores_capazes_de_tudo = set.intersection(*sets_colaboradores) if sets_colaboradores else set()
    permite_escolha_profissional = (len(servicos_selecionados) <= 1) or (len(colaboradores_capazes_de_tudo) > 0)

    profissional_orig_id = None
    if agendamento_original and getattr(agendamento_original, 'itens', None):
        primeiro_item = agendamento_original.itens[0]
        profissional_orig_id = _normalizar_uuid_colaborador(getattr(primeiro_item, 'colaborador_id_contrato', None))

    prof_arg = request.args.get('profissional_id') or request.args.get('colaborador_id_contrato')
    rascunho_colab_get = getattr(rascunho, 'colaborador_id', None) if rascunho else None

    profissional_id_selecionado = (
            _normalizar_uuid_colaborador(prof_arg) or
            _normalizar_uuid_colaborador(rascunho_colab_get) or
            profissional_orig_id
    )

    query_colaboradores = ColaboradorContrato.query.options(
        joinedload(ColaboradorContrato.cargo),
        joinedload(ColaboradorContrato.cadastro_modulo)
    ).filter(
        ColaboradorContrato.id_local == empresa.id,
        ColaboradorContrato.status_profissional == 'ativo',
        ColaboradorContrato.data_desligamento.is_(None)
    )

    if todos_servicos_ids:
        query_colaboradores = query_colaboradores.join(
            EseColaboradorServicoHabilidade,
            EseColaboradorServicoHabilidade.contrato_id == ColaboradorContrato.id
        ).filter(
            EseColaboradorServicoHabilidade.servico_oferecido_id.in_(todos_servicos_ids)
        ).distinct()

    colaboradores = query_colaboradores.all()

    colaboradores_payload = [
        {
            'id': str(c.id).strip(),
            'nome': c.nome,
            'cargo': getattr(c, 'nome_cargo_formatado', 'Especialista'),
            'foto_url': c.url_foto_profissional,
            'escala': getattr(c, 'escala_vigente', None)
        }
        for c in colaboradores
    ]

    categorias_ids = list({s.taxonomia_id for s in servicos_oferecidos if getattr(s, 'taxonomia_id', None)})
    categorias = Taxonomia.query.filter(Taxonomia.id.in_(categorias_ids)).all() if categorias_ids else []

    beneficiarios = []
    if current_user.is_authenticated:
        cliente_id_str = str(getattr(current_user, 'id', ''))
        beneficiarios = ClienteBeneficiario.query.filter_by(
            cliente_id=cliente_id_str,
            ativo=True
        ).order_by(ClienteBeneficiario.nome.asc()).all()

    categoria_slug = getattr(getattr(empresa, 'categoria_rel', None), 'slug', '')
    requer_triagem_beneficiario = categoria_slug in {'saude', 'odontologia', 'veterinaria', 'estetica', 'oficina',
                                                     'lava-jato'}

    atendimentos_nao_realizados = []
    if cliente_id:
        atendimentos_nao_realizados = AghAgendamento.query.filter(
            AghAgendamento.cliente_id == cliente_id,
            AghAgendamento.status.in_(['CANCELADO', 'NAO_COMPARECEU', 'PENDENTE'])
        ).all()

    servico_id_principal = request.args.get('servico_id', type=int) or (
        todos_servicos_ids[0] if todos_servicos_ids else None
    )

    return render_template(
        'agenda/agendamento_passo_unico.html',
        empresa=empresa,
        categorias=categorias,
        servicos=servicos_oferecidos,
        servicos_selecionados=servicos_selecionados,
        servicos_ids_string=','.join(map(str, todos_servicos_ids)),
        servicos_rascunho_ids=todos_servicos_ids,
        valor_total_cobrado=valor_total_cobrado,
        tempo_total=tempo_total_minutos,
        duracao_total_formatada=_formatar_duracao(tempo_total_minutos),
        colaboradores=colaboradores,
        profissionais=colaboradores,
        beneficiarios=beneficiarios,
        beneficiario_id_selecionado=beneficiario_id_selecionado,
        colaboradores_payload=colaboradores_payload,
        profissional_id_selecionado=profissional_id_selecionado,
        permite_escolha_profissional=permite_escolha_profissional,
        data_atual=datetime.now(TZ_SP).strftime('%Y-%m-%d'),
        data_selecionada=data_selecionada,
        horario_selecionado=horario_selecionado,
        tempo_minimo_empresa=tempo_minimo_empresa,
        requer_triagem_beneficiario=requer_triagem_beneficiario,
        servico_id_selecionado=servico_id_principal,
        rascunho=rascunho,
        data_limite_maxima=data_expiracao_calculada.strftime('%Y-%m-%d') if data_expiracao_calculada else None,
        modo_edicao=agendamento_original is not None,
        atendimentos_nao_realizados=atendimentos_nao_realizados,
        agendamento_original=agendamento_original,
        agendamento_sucesso=True
    )


def obter_profissionais_empresa(empresa_id):
    """
    Retorna todos os colaboradores ativos da empresa (incluindo o proprietário)
    que possuem pelo menos uma escala de trabalho ativa configurada.
    """
    tem_escala_ativa = exists().where(
        EscalaTrabalhoColaborador.contrato_id == ColaboradorContrato.id,
        EscalaTrabalhoColaborador.ativo == True
    )

    return (
        ColaboradorContrato.query
        .filter(
            ColaboradorContrato.empresa_id == empresa_id,
            ColaboradorContrato.status_profissional == 'ativo',
            ColaboradorContrato.data_desligamento.is_(None),
            tem_escala_ativa
        )
        .all()
    )


def buscar_colaboradores_elegiveis(id_local: int, id_contrato=None) -> list[ColaboradorContrato]:
    if not id_local:
        return []

    tem_escala_ativa = exists().where(
        EscalaTrabalhoColaborador.contrato_id == ColaboradorContrato.id,
        EscalaTrabalhoColaborador.ativo == True
    )

    query = ColaboradorContrato.query.options(
        joinedload(ColaboradorContrato.cadastro_modulo),
        joinedload(ColaboradorContrato.cargo)
    ).filter(
        ColaboradorContrato.id_local == id_local,
        ColaboradorContrato.status_profissional == 'ativo',
        ColaboradorContrato.data_desligamento.is_(None),
        tem_escala_ativa
    )

    if id_contrato:
        id_str = str(id_contrato).strip()
        # Permite buscar tanto pelo CHAR(36) id_cadastro_cliente quanto pela PK Integer
        query = query.filter(
            (ColaboradorContrato.id_cadastro_cliente == id_str) |
            (ColaboradorContrato.id == id_contrato if id_str.isdigit() else False)
        )

    return query.all()


MESES_PTBR = {
    1: 'Janeiro', 2: 'Fevereiro', 3: 'Março', 4: 'Abril',
    5: 'Maio', 6: 'Junho', 7: 'Julho', 8: 'Agosto',
    9: 'Setembro', 10: 'Outubro', 11: 'Novembro', 12: 'Dezembro'
}


@agenda_bp.route('/api/agendamentos-grid', methods=['GET'], strict_slashes=False)
def api_agendamentos_grid():
    """
    MOTOR DE CONSULTA: MATRIZ DE AGENDAMENTOS E GRADE OPERACIONAL DO BALCÃO
    """
    from feedin.utils import _parse_profissional_id

    empresa_id = request.args.get("empresa_id", type=int)
    data_inicio_str = request.args.get("data_inicio")  # YYYY-MM-DD
    data_fim_str = request.args.get("data_fim")  # YYYY-MM-DD

    # Captura como string bruta para tratar 'todos', 'null', 'undefined'
    profissional_id_raw = request.args.get('profissional_id')

    if not empresa_id or not data_inicio_str or not data_fim_str:
        return jsonify({"erro": "Parâmetros 'empresa_id', 'data_inicio' e 'data_fim' são obrigatórios"}), 400

    try:
        dt_inicio = datetime.strptime(data_inicio_str, '%Y-%m-%d')
        # Limite do dia final até 23:59:59.999999
        dt_fim = datetime.combine(datetime.strptime(data_fim_str, '%Y-%m-%d').date(), time.max)
    except ValueError:
        return jsonify({'erro': 'Formato de data inválido. Use YYYY-MM-DD.'}), 400

    # Sanitização robusta do profissional_id
    prof_id = None
    if profissional_id_raw and str(profissional_id_raw).strip().lower() not in ['todos', 'null', 'undefined', '0', '']:
        try:
            parsed = _parse_profissional_id(profissional_id_raw)
            if parsed and int(parsed) > 0:
                prof_id = int(parsed)
        except (ValueError, TypeError):
            prof_id = None

    # 1. Query Principal com Eager Loading
    # Nota: Não filtramos status != 'cancelado' para permitir a renderização dos badges de cancelamento e métricas precisas no Balcão
    query = AghAgendamento.query.options(
        joinedload(AghAgendamento.profissional).joinedload(ColaboradorContrato.cadastro_modulo),
        joinedload(AghAgendamento.cliente),
        selectinload(AghAgendamento.itens).joinedload(AghAgendamentoItem.servico)
    ).filter(
        AghAgendamento.empresa_id == empresa_id,
        AghAgendamento.data_hora_inicio >= dt_inicio,
        AghAgendamento.data_hora_inicio <= dt_fim
    )

    if prof_id is not None:
        query = query.filter(AghAgendamento.profissional_id == prof_id)

    agendamentos = query.order_by(AghAgendamento.data_hora_inicio.asc()).all()

    # 2. Mapeamento eficiente de Contatos
    cliente_ids = list({ag.cliente_id for ag in agendamentos if ag.cliente_id})
    contatos_map = {}
    if cliente_ids:
        contatos_db = ClienteContato.query.filter(
            ClienteContato.cliente_id.in_(cliente_ids)
        ).all()

        for c in contatos_db:
            cid = c.cliente_id
            if cid not in contatos_map or c.is_padrao or c.tipo == 'whatsapp':
                contatos_map[cid] = c.valor

    # 3. Mapeamento de Beneficiários
    beneficiario_ids = list({
        getattr(ag, 'beneficiario_id', None) or getattr(ag, 'cliente_beneficiario_id', None)
        for ag in agendamentos
        if getattr(ag, 'beneficiario_id', None) or getattr(ag, 'cliente_beneficiario_id', None)
    })

    beneficiarios_map = {}
    if beneficiario_ids:
        beneficiarios_db = ClienteBeneficiario.query.filter(
            ClienteBeneficiario.id.in_(beneficiario_ids)
        ).all()
        beneficiarios_map = {b.id: b for b in beneficiarios_db}

    # 4. Rótulo do mês em PT-BR para sincronização
    nome_mes = MESES_PTBR.get(dt_inicio.month, '')
    mes_extenso = f"{nome_mes} de {dt_inicio.year}" if nome_mes else dt_inicio.strftime('%B/%Y')

    resultado = []
    for ag in agendamentos:
        servicos_nomes = [item.servico.nome for item in ag.itens if item.servico] if ag.itens else []

        # Formatação do telefone do cliente
        cliente_telefone = contatos_map.get(ag.cliente_id, "") if ag.cliente_id else ""
        if not cliente_telefone and ag.cliente:
            cliente_telefone = getattr(ag.cliente, 'whatsapp', '') or getattr(ag.cliente, 'telefone', '') or ""

        # Mapeamento do beneficiário
        ben_id = getattr(ag, 'beneficiario_id', None) or getattr(ag, 'cliente_beneficiario_id', None)
        ben_obj = beneficiarios_map.get(ben_id) if ben_id else None

        dt_fim_ag = ag.data_hora_fim or ag.data_hora_inicio

        # Resolução Desacoplada do Nome do Profissional (Priorizando contrato / módulo de cadastro local)
        prof_nome = "Equipe / Não atribuído"
        if ag.profissional:
            if hasattr(ag.profissional, 'nome_exibicao') and ag.profissional.nome_exibicao:
                prof_nome = ag.profissional.nome_exibicao
            elif ag.profissional.cadastro_modulo and getattr(ag.profissional.cadastro_modulo, 'nome', None):
                prof_nome = ag.profissional.cadastro_modulo.nome
            elif getattr(ag.profissional, 'nome', None):
                prof_nome = ag.profissional.nome
            elif getattr(ag.profissional, 'usuario', None) and getattr(ag.profissional.usuario, 'nome', None):
                prof_nome = ag.profissional.usuario.nome

        # Resolução do Nome do Cliente
        cliente_nome = "Cliente Balcão"
        if ag.cliente and getattr(ag.cliente, 'nome', None):
            cliente_nome = ag.cliente.nome

        resultado.append({
            "id": ag.id,
            "empresa_id": ag.empresa_id,
            "profissional_id": ag.profissional_id,
            "profissional_nome": prof_nome,
            "cliente_id": ag.cliente_id,
            "cliente_nome": cliente_nome,
            "cliente_telefone": cliente_telefone,

            "beneficiario_id": ben_id,
            "beneficiario_nome": ben_obj.nome if ben_obj else None,
            "beneficiario_tipo": getattr(ben_obj, 'tipo_persona', None) if ben_obj else None,

            # Propriedades de data/hora consumidas no Front-end
            "data_dia": ag.data_hora_inicio.strftime('%Y-%m-%d'),
            "data_inicio": ag.data_hora_inicio.strftime('%Y-%m-%d %H:%M'),
            "data_fim": dt_fim_ag.strftime('%Y-%m-%d %H:%M'),
            "horario_inicio": ag.data_hora_inicio.strftime('%H:%M'),
            "horario_fim": dt_fim_ag.strftime('%H:%M'),
            "mes_rotulo": mes_extenso,

            "valor_total": float(ag.valor_total or 0.0),
            "status": ag.status,
            "tipo_origem": getattr(ag, 'tipo_origem', 'online'),
            "servicos": servicos_nomes
        })

    return jsonify(resultado)


@agenda_bp.route('/api/metricas-dia', methods=['GET'], strict_slashes=False)
def api_metricas_dia():
    """
    🌐 ENDPOINT: MÉTRICAS DIÁRIAS DO BALCÃO
    --------------------------------------------------------------------------------------
    Recebe os filtros via Query Params (empresa_id, data, profissional_id), trata
    a sanitização das entradas e orquestra a resposta JSON para o Frontend.
    """

    from feedin.utils import _parse_profissional_id

    empresa_id = request.args.get("empresa_id", type=int)
    data_str = request.args.get("data") # Formato esperado: 'YYYY-MM-DD'
    profissional_id = _parse_profissional_id(request.args.get("profissional_id"))

    if not empresa_id or not data_str:
        return jsonify({"erro": "Parâmetros 'empresa_id' e 'data' são obrigatórios"}), 400

    try:
        data_consulta = datetime.strptime(data_str, '%Y-%m-%d')
    except ValueError:
        return jsonify({'erro': 'Formato de data inválido. Use YYYY-MM-DD.'}), 400

    # Chama a função pura e isolada do queries.py
    metricas = buscar_metricas_diarias(
        empresa_id=empresa_id,
        data_consulta=data_consulta,
        profissional_id=profissional_id
    )

    return jsonify(metricas), 200


@agenda_bp.route('/api/agendamentos-dia', methods=['GET'], strict_slashes=False)
@login_required
def api_agendamentos_dia():
    """
    🌐 ENDPOINT: GRADE DE AGENDAMENTOS DIÁRIOS
    --------------------------------------------------------------------------------------
    Retorna a lista estruturada de atendimentos para popular os cards da agenda.
    """

    from feedin.utils import _parse_profissional_id

    empresa_id = request.args.get('empresa_id', type=int)
    data_str = request.args.get('data')

    # Usa a mesma higienização da rota de métricas
    raw_prof = request.args.get('profissional_id')
    profissional_id = _parse_profissional_id(raw_prof) if '_parse_profissional_id' in globals() else (
        int(raw_prof) if raw_prof and raw_prof.isdigit() else None)

    print(
        f"\n🔍 [DEBUG AGENDA] Params recebidos -> empresa_id: {empresa_id}, data: {data_str}, prof_id: {profissional_id}")

    if not empresa_id or not data_str:
        return jsonify({"erro": "Parâmetros 'empresa_id' e 'data' são obrigatórios"}), 400

    try:
        agendamentos = buscar_agendamentos_dia(
            empresa_id=empresa_id,
            data_str=data_str,
            profissional_id=profissional_id
        )
        print(f"✅ [DEBUG AGENDA] Sucesso! Encontrados {len(agendamentos)} registros.")
        return jsonify(agendamentos), 200

    except Exception as e:
        print(f"❌ [DEBUG AGENDA] ERRO CRÍTICO NA CONSULTA: {str(e)}")
        import traceback
        traceback.print_exc()
        return jsonify({'erro': str(e)}), 500


def verificar_empresa_funciona_no_dia(empresa_id: int, data_alvo: date) -> bool:
    dia_semana_py = data_alvo.weekday()

    # 1. Verifica exceção de calendário cadastrada na empresa
    excecao = EseExcecaoCalendario.query.filter(
        EseExcecaoCalendario.empresa_id == empresa_id,
        EseExcecaoCalendario.contrato_id.is_(None),
        EseExcecaoCalendario.ativo == True,
        EseExcecaoCalendario.data_inicio <= data_alvo,
        EseExcecaoCalendario.data_fim >= data_alvo
    ).first()

    if excecao:
        return bool(excecao.trabalha)

    # 2. Verifica horário de funcionamento regular da empresa
    horario = EseHorarioFuncionamento.query.filter_by(
        empresa_id=empresa_id,
        dia_semana=dia_semana_py
    ).first()

    return horario is not None


def verificar_colaborador_trabalha_no_dia(colaborador_id: int, data_alvo: date) -> bool:
    # Verifica se há exceção de folga/afastamento cadastrada para o ColaboradorContrato.id
    excecao = EseExcecaoCalendario.query.filter(
        EseExcecaoCalendario.contrato_id == colaborador_id,
        EseExcecaoCalendario.ativo == True,
        EseExcecaoCalendario.data_inicio <= data_alvo,
        EseExcecaoCalendario.data_fim >= data_alvo
    ).first()

    if excecao and not excecao.trabalha:
        return False

    return True


def obter_horario_fechamento_empresa(empresa_id: int, data_alvo: date):
    """
    Retorna o horário de fechamento da empresa para o dia informado (time object ou None).
    """
    dia_semana_py = data_alvo.weekday()

    # 1. Exceção com horário específico
    excecao = EseExcecaoCalendario.query.filter(
        EseExcecaoCalendario.empresa_id == empresa_id,
        EseExcecaoCalendario.contrato_id.is_(None),
        EseExcecaoCalendario.ativo == True,
        EseExcecaoCalendario.data_inicio <= data_alvo,
        EseExcecaoCalendario.data_fim >= data_alvo
    ).first()

    if excecao:
        if not excecao.trabalha:
            return None
        if excecao.fim_expediente:
            return excecao.fim_expediente

    # 2. Horário normal de funcionamento
    ultimo_horario = EseHorarioFuncionamento.query.filter_by(
        empresa_id=empresa_id,
        dia_semana=dia_semana_py
    ).order_by(EseHorarioFuncionamento.horario_fechamento.desc()).first()

    return ultimo_horario.horario_fechamento if ultimo_horario else None


# --------------------------------------------------------------------------
# ⚙️ FUNÇÕES AUXILIARES E MOTOR UNIFICADO
# --------------------------------------------------------------------------
def obter_proximo_dia_disponivel(empresa_id: int, colaborador_id: int = None, data_referencia: date = None):
    """
    Retorna a data válida mais próxima considerando expediente, escalas e exceções do calendário.
    """
    agora = datetime.now()
    data_alvo = data_referencia or agora.date()
    max_tentativas = 30
    tentativas = 0

    while tentativas < max_tentativas:
        slots, _, colabs = obter_colaboradores_e_horarios_disponiveis(
            empresa_id=empresa_id,
            data_consulta=data_alvo,
            profissional_id=colaborador_id
        )

        # Se for hoje, valida se ainda restam slots futuros
        if data_alvo == agora.date():
            hora_atual_str = agora.strftime('%H:%M')
            slots = [s for s in slots if s > hora_atual_str]

        if slots and colabs:
            return data_alvo

        data_alvo += timedelta(days=1)
        tentativas += 1

    return data_alvo


@agenda_bp.route('/api/colaboradores-disponiveis', methods=['GET'], strict_slashes=False)
@login_required
def api_colaboradores_disponiveis():
    empresa_id = request.args.get("empresa_id", type=int)
    data_hora_str = request.args.get("data_hora")  # 'YYYY-MM-DD HH:MM'
    servicos_raw = request.args.get('servicos', '')

    if not empresa_id or not data_hora_str:
        return jsonify({"erro": "Parâmetros 'empresa_id' e 'data_hora' são obrigatórios"}), 400

    try:
        data_hora_inicio = datetime.strptime(data_hora_str, '%Y-%m-%d %H:%M')
    except ValueError:
        return jsonify({'erro': 'Formato de data_hora inválido. Use YYYY-MM-DD HH:MM'}), 400

    hora_desejada = data_hora_inicio.strftime('%H:%M')
    servico_ids = [int(s) for s in servicos_raw.split(',') if s.isdigit()]

    # Chama o motor com a estrutura exata do seu projeto
    colabs_aptos, mapa_horarios = obter_colaboradores_e_horarios_disponiveis(
        empresa_id=empresa_id,
        data_consulta=data_hora_inicio.date(),
        servico_ids=servico_ids
    )

    colabs_livres = [
        colab for colab in colabs_aptos
        if hora_desejada in mapa_horarios.get(colab.id, [])
    ]

    resposta = [
        {
            "id": c.id,
            "nome": c.nome  # Usa a property @property def nome do ColaboradorContrato
        }
        for c in colabs_livres
    ]

    return jsonify(resposta), 200


def obter_publicidade_agenda(cliente, empresa_agendada_id=None):
    """Adapta a inteligência do Core para o PWA da Agenda.

    - Respeita o filtro de concorrência (não mostra concorrente do
    estabelecimento atual). - Prioriza tags dos serviços que o cliente costuma
    consumir. - Serve parceiros locais no mesmo tom de comunidade.
    """
    with db.session.no_autoflush:
        tag_vencedora = None

        # 1. CAPTURA AFINIDADE PELO HISTÓRICO DE SERVIÇOS DO CLIENTE
        if cliente and hasattr(cliente, 'agendamentos') and cliente.agendamentos:
            try:
                tags_servicos_cliente = set()

                # Trata de forma híbrida caso seja Query ou Lista em memória (InstrumentedList)
                if hasattr(cliente.agendamentos, 'limit'):
                    agendamentos_recentes = cliente.agendamentos.limit(
                        10
                    ).all()
                else:
                    agendamentos_recentes = cliente.agendamentos[:10]

                for ag in agendamentos_recentes:
                    # Verifica se o agendamento tem itens vinculados
                    itens_ag = getattr(ag, 'itens', [])
                    for item in itens_ag:
                        servico = getattr(item, 'servico', None)
                        if servico and hasattr(servico, 'tags') and servico.tags:
                            tags_lista = (
                                servico.tags.all()
                                if hasattr(servico.tags, 'all')
                                else servico.tags
                            )
                            tags_servicos_cliente.update(
                                [t for t in tags_lista if t]
                            )

                if tags_servicos_cliente:
                    tag_vencedora = random.choice(list(tags_servicos_cliente))
            except Exception as e:
                print(
                    f'DEBUG PUBLICIDADE: Erro ao mapear tags do cliente -> {e}'
                )

        # Contingência: se o cliente não tiver histórico, pega a tag da empresa atual
        if not tag_vencedora and empresa_agendada_id:
            try:
                from feedin.models import Local

                empresa_atual = Local.query.get(empresa_agendada_id)
                if empresa_atual and hasattr(empresa_atual, 'tags'):
                    tags_empresa = (
                        empresa_atual.tags.all()
                        if hasattr(empresa_atual.tags, 'all')
                        else empresa_atual.tags
                    )
                    if tags_empresa:
                        tag_vencedora = random.choice(
                            [t for t in tags_empresa if t]
                        )
            except Exception:
                pass

        # 2. FILTRO DE CONCORRÊNCIA (Regra de Ouro do Core)
        categoria_bloqueada_id = None
        if empresa_agendada_id:
            try:
                from feedin.models import Local

                empresa_atual = Local.query.get(empresa_agendada_id)
                if empresa_atual:
                    categoria_bloqueada_id = getattr(
                        empresa_atual, 'id_categoria_principal', None
                    )
            except Exception:
                pass

        # 3. BUSCA SELETIVA NO `LocalAnuncio` (Tabela nativa do Core)
        try:
            from feedin.models import Local, LocalAnuncio

            query = LocalAnuncio.query.filter(LocalAnuncio.status == 'ativo')

            if tag_vencedora:
                query = query.filter(
                    LocalAnuncio.taxonomia_id == tag_vencedora.id
                )

            # Aplica a trava antirrivalidade
            if empresa_agendada_id and categoria_bloqueada_id:
                query = query.join(
                    Local, LocalAnuncio.local_id == Local.id
                ).filter(
                    db.or_(
                        LocalAnuncio.local_id
                        == empresa_agendada_id,  # Anúncio do próprio local parceiro
                        Local.id_categoria_principal
                        != categoria_bloqueada_id,  # Ou segmento diferente
                    )
                )

            anuncios = query.order_by(func.random()).all()

            if not anuncios:
                return None

            # Prioriza anúncios com plano patrocinado
            patrocinados = [
                a
                for a in anuncios
                if getattr(a, 'plano_marketing', None) == 'patrocinado'
            ]
            anuncio_escolhido = patrocinados[0] if patrocinados else anuncios[0]

            # Atribui o texto contextual formatado
            anuncio_escolhido.tag_referencia_nome = (
                tag_vencedora.nome if tag_vencedora else 'Destaque'
            )
            anuncio_escolhido.texto_formatado = f"Parceiro recomendado em Piracicaba no segmento de {anuncio_escolhido.tag_referencia_nome}!"
            anuncio_escolhido.is_house_ad = False

            # Telemetria de visualização atômica (Sem autoflush friction)
            try:
                db.session.query(LocalAnuncio).filter(
                    LocalAnuncio.id == anuncio_escolhido.id
                ).update(
                    {'visualizacoes': LocalAnuncio.visualizacoes + 1},
                    synchronize_session=False,
                )
            except Exception as e:
                print(f'Erro ao registrar view do banner na Agenda: {e}')

            return anuncio_escolhido

        except Exception as e:
            print(f'DEBUG PUBLICIDADE: Erro ao buscar LocalAnuncio -> {e}')
            return None


@agenda_bp.route("/reserva-temporaria", methods=["POST"], strict_slashes=False)
@login_required
def reserva_temporaria():
    from datetime import datetime, timedelta
    import pytz
    from feedin.utils import _parse_profissional_id

    data = request.get_json() or {}

    empresa_id = data.get("empresa_id")
    profissional_id_param = data.get("profissional_id") or data.get("colaborador_id")
    servico_ids = data.get("servico_ids", [])
    data_hora_str = data.get("data_hora_inicio")

    if not empresa_id or not servico_ids or not data_hora_str:
        return jsonify({"sucesso": False, "mensagem": "Parâmetros obrigatórios ausentes."}), 400

    profissional_id = _parse_profissional_id(profissional_id_param) if profissional_id_param else None

    # 1. Identificação do Cliente autenticado
    cliente = getattr(current_user, "cliente", None)
    if not cliente:
        cliente = ModCadastroCliente.query.filter_by(usuario_id=current_user.id).first()

    if not cliente:
        return jsonify({"sucesso": False, "mensagem": "Perfil de cliente não localizado para o usuário logado."}), 403

    # 2. Parse da Data/Hora e Fuso Horário Local
    tz_local = pytz.timezone("America/Sao_Paulo")
    agora_local = datetime.now(tz_local).replace(tzinfo=None)

    try:
        if "T" in data_hora_str:
            data_hora_inicio = datetime.fromisoformat(data_hora_str).replace(tzinfo=None)
        else:
            data_hora_inicio = datetime.strptime(data_hora_str, "%Y-%m-%d %H:%M")
    except ValueError:
        return jsonify({"sucesso": False, "mensagem": "Formato de data/hora inválido. Use YYYY-MM-DD HH:MM."}), 400

    if data_hora_inicio <= agora_local:
        return jsonify({"sucesso": False, "mensagem": "Não é possível reservar um horário no passado."}), 400

    # 3. Carregamento dos Serviços e Conversão Blindada da Duração
    servicos = EseServicoOferecido.query.filter(
        EseServicoOferecido.id.in_(servico_ids),
        EseServicoOferecido.empresa_id == empresa_id
    ).all()

    if not servicos:
        return jsonify({"sucesso": False, "mensagem": "Serviços não encontrados."}), 404

    def extrair_minutos_servico(s):
        # Tenta pegar duracao_minutos ou tempo_duracao
        val = getattr(s, 'duracao_minutos', None) or getattr(s, 'tempo_duracao', None)
        if not val:
            return 30

        # Se for um inteiro ou string numérica (ex: 45 ou "45")
        if isinstance(val, int) or (isinstance(val, str) and val.isdigit()):
            return int(val)

        # Se for string no formato HH:MM (ex: "02:00" ou "00:45")
        if isinstance(val, str) and ":" in val:
            try:
                partes = val.split(":")
                return (int(partes[0]) * 60) + int(partes[1])
            except (ValueError, IndexError):
                return 30
        return 30

    duracao_total_min = sum(extrair_minutos_servico(s) for s in servicos)
    if duracao_total_min <= 0:
        duracao_total_min = 30

    data_hora_fim = data_hora_inicio + timedelta(minutes=duracao_total_min)

    # 4. Checagem de Conflito de Horário no Banco
    query_conflito = AghAgendamento.query.filter(
        AghAgendamento.empresa_id == empresa_id,
        AghAgendamento.status != "cancelado",
        AghAgendamento.data_hora_inicio < data_hora_fim,
        AghAgendamento.data_hora_fim > data_hora_inicio,
        db.or_(
            AghAgendamento.status != "soft_lock",
            db.and_(
                AghAgendamento.status == "soft_lock",
                AghAgendamento.expira_em > agora_local,
            )
        )
    )

    if profissional_id:
        query_conflito = query_conflito.filter(AghAgendamento.profissional_id == profissional_id)

    if query_conflito.first():
        return jsonify({
            "sucesso": False,
            "mensagem": "O horário selecionado acabou de ser reservado ou não está mais disponível."
        }), 409

    # 5. Persistência da Reserva Temporária (Soft Lock de 10 minutos)
    expira_em = agora_local + timedelta(minutes=10)

    novo_agendamento = AghAgendamento(
        empresa_id=empresa_id,
        profissional_id=profissional_id,
        cliente_id=cliente.id,
        data_hora_inicio=data_hora_inicio,
        data_hora_fim=data_hora_fim,
        status="soft_lock",
        expira_em=expira_em,
        origem="cliente"
    )

    db.session.add(novo_agendamento)
    db.session.commit()

    return jsonify({
        "sucesso": True,
        "agendamento_id": novo_agendamento.id,
        "expira_em": expira_em.strftime("%Y-%m-%d %H:%M:%S"),
        "mensagem": "Horário reservado com sucesso!"
    }), 201


# snippet de contexto preparado na rota Flask
@agenda_bp.route('/local/<int:local_id>/detalhes')
def ver_detalhes_local(local_id):
    local = Local.query.get_or_404(local_id)

    # 1. Agrupamento de Serviços
    servicos_agrupados = {}
    servicos = EseServicoOferecido.query.filter_by(empresa_id=local.id) \
        .join(Taxonomia) \
        .order_by(EseServicoOferecido.grupo, Taxonomia.nome).all()

    for s in servicos:
        grupo_nome = f"Grupo {s.grupo}" if s.grupo else "Serviços Gerais"
        if grupo_nome not in servicos_agrupados:
            servicos_agrupados[grupo_nome] = []
        servicos_agrupados[grupo_nome].append(s)

    # 2. Resumo de Rating
    rating_data = local.get_rating_data()

    # 3. Busca de Colaboradores Ativos do Local
    colaboradores = ColaboradorContrato.query.options(
        joinedload(ColaboradorContrato.cargo),
        joinedload(ColaboradorContrato.cadastro_modulo)
    ).filter(
        ColaboradorContrato.id_local == local_id,
        ColaboradorContrato.status_profissional == 'ativo',
        ColaboradorContrato.data_desligamento.is_(None)
    ).all()

    servicos_ordenados = sorted(
        servicos or [],
        key=lambda s: (
            str(getattr(s, 'grupo', '') or ''),
            str(getattr(s, 'descricao_servico', '') or '')
        )
    )

    return render_template(
        'empresa/perfil_institucional.html',
        local=local,
        rating=rating_data,
        servicos_agrupados=servicos_agrupados,
        servicos=servicos_ordenados,
        colaboradores=colaboradores
    )


def obter_passo_grade_empresa(empresa_id: int) -> int:
    """
    Busca o menor tempo total de bloqueio (duração + intervalo) entre os serviços
    oferecidos pela empresa para definir o incremento da grade de horários.
    Retorna o valor em minutos (mínimo de 15 min para evitar loops excessivos).
    """
    servicos = EseServicoOferecido.query.filter_by(empresa_id=empresa_id).all()
    if not servicos:
        return 30  # Fallback padrão caso a empresa não tenha serviços cadastrados

    menor_tempo = min(s.tempo_total_bloqueio_minutos for s in servicos)

    # Garante que o incremento não seja menor que 15 min para performance
    return max(menor_tempo, 15)


@agenda_bp.route('/api/rascunho/salvar', methods=['POST'])
def api_salvar_rascunho():
    """
    📌 API SILENCIOSA (AJAX) - AUTOSAVE DO RASCUNHO EM TEMPO REAL
    Sincroniza serviços, datas e profissionais com o rascunho ativo.
    """
    dados = request.get_json() or {}
    empresa_id = dados.get('empresa_id', type=int)

    if not empresa_id:
        return jsonify({'status': 'erro', 'mensagem': 'Empresa não informada.'}), 400

    cliente_id = current_user.id if current_user.is_authenticated else None
    session_token = session.get('agendamento_session_token')

    if not cliente_id and not session_token:
        session_token = secrets.token_hex(16)
        session['agendamento_session_token'] = session_token

    # 1. Busca ou cria o rascunho ativo
    q_rascunho = AghAgendamentoRascunho.query.filter_by(
        empresa_id=empresa_id,
        status='servicos_selecionados'
    )
    q_rascunho = q_rascunho.filter_by(cliente_id=cliente_id) if cliente_id else q_rascunho.filter_by(
        session_token=session_token)
    rascunho = q_rascunho.first()

    if not rascunho:
        rascunho = AghAgendamentoRascunho(
            empresa_id=empresa_id,
            cliente_id=cliente_id,
            session_token=session_token if not cliente_id else None,
            status='servicos_selecionados'
        )
        db.session.add(rascunho)
        db.session.flush()

    # 2. Atualiza cabeçalho do rascunho
    if 'profissional_id' in dados:
        rascunho.colaborador_id = dados.get('profissional_id', type=int)
    if 'data_agendamento' in dados:
        rascunho.data_agendamento = dados.get('data_agendamento')
    if 'horario_agendamento' in dados:
        rascunho.horario_agendamento = dados.get('horario_agendamento')
    if 'beneficiario_id' in dados:
        rascunho.beneficiario_id = dados.get('beneficiario_id', type=int)
    if 'observacoes' in dados:
        rascunho.observacoes = dados.get('observacoes', '')

    rascunho.atualizado_em = datetime.now(ZoneInfo('America/Sao_Paulo'))

    # 3. ATUALIZAÇÃO DOS ITENS (RESOLVE O ACÚMULO E DESMARCAÇÃO)
    # Se 'servico_ids' for enviado na requisição (mesmo que seja lista vazia [])
    if 'servico_ids' in dados:
        servico_ids = dados.get('servico_ids', [])

        # 🗑️ Sincronização: Remove SEMPRE todos os itens anteriores do rascunho
        AghAgendamentoRascunhoItem.query.filter_by(rascunho_id=rascunho.id).delete(synchronize_session=False)
        db.session.expire(rascunho, ['itens'])  # Força o SQLAlchemy a recarregar a lista de itens limpa

        valor_total = 0.0

        if servico_ids:
            # Busca os serviços e preços vigentes na empresa
            servicos_com_precos = db.session.query(
                EseServicoOferecido.id,
                EseServicoOferecido.tempo_duracao,
                EseServicoPreco.novo_valor
            ).join(
                EseServicoPreco,
                (EseServicoPreco.empresa_id == empresa_id) &
                (EseServicoPreco.taxonomia_id == EseServicoOferecido.taxonomia_id),
                isouter=True
            ).filter(
                EseServicoOferecido.empresa_id == empresa_id,
                EseServicoOferecido.id.in_(servico_ids)
            ).all()

            for s_id, tempo_duracao, preco_valor in servicos_com_precos:
                preco_unitario = float(preco_valor) if preco_valor is not None else 0.0
                duracao = int(tempo_duracao) if tempo_duracao and int(tempo_duracao) > 0 else 30

                valor_total += preco_unitario

                novo_item = AghAgendamentoRascunhoItem(
                    rascunho_id=rascunho.id,
                    servico_id=s_id,
                    preco_unitario=preco_unitario,
                    duracao_minutos=duracao
                )
                db.session.add(novo_item)

        rascunho.valor_total = valor_total

    db.session.commit()

    return jsonify({
        'status': 'sucesso',
        'rascunho_id': rascunho.id,
        'valor_total': float(rascunho.valor_total)
    })


def obter_grade_agendamento_empresa(
        empresa_id: int,
        data_alvo,
        duracao_total_minutos: int,
        contrato_id: int = None
) -> dict:
    """
    Orquestra o cálculo de disponibilidade:
    - Se contrato_id for informado (>0): Roda a função original para o profissional.
    - Se contrato_id for None/0 ("Qualquer um"): Roda a função original para todos os profissionais ativos
      e consolida quem está livre em cada slot.

    Retorna:
      {
        '08:00': [id_contrato1, id_contrato2],
        '08:30': [id_contrato2],
        '09:00': []
      }
    """
    empresa = EseEmpresa.query.get(empresa_id)
    if not empresa or not empresa.local_id:
        return {}

    if contrato_id and int(contrato_id) > 0:
        colaboradores = ColaboradorContrato.query.filter_by(
            id=contrato_id,
            status_profissional='ativo'
        ).all()
    else:
        colaboradores = ColaboradorContrato.query.filter_by(
            id_local=empresa.local_id,
            status_profissional='ativo'
        ).filter(ColaboradorContrato.data_desligamento.is_(None)).all()

    mapa_slots = {}

    for c in colaboradores:
        # Chama a SUA FUNÇÃO ORIGINAL existente!
        slots_colab = calcular_slots_disponiveis_colaborador(
            empresa_id=empresa_id,
            contrato_id=c.id,
            data_alvo=data_alvo,
            duracao_minutos_override=duracao_total_minutos
        )

        for hr in slots_colab:
            if hr not in mapa_slots:
                mapa_slots[hr] = []
            mapa_slots[hr].append(c.id)

    # Retorna dicionário ordenado pelo horário
    return dict(sorted(mapa_slots.items()))


def calcular_tolerancia_agendamento(agendamento, config_agenda=None) -> int:
    """Calcula o tempo de tolerância de atraso (em minutos) para um agendamento.

    Regra de Negócio:
    1. Se houver configuração ativa com 'tolerancia_atraso_minutos > 0', usa esse valor fixo.
    2. Caso contrário (0 ou None), calcula a tolerância como a soma dos 'tempo_intervalo'
       de cada serviço pertencente ao agendamento.
    3. Se o resultado final ainda for 0, retorna 0 (ou a tolerância mínima desejada).
    """
    # 1. Regra Prioritária: Tolerância parametrizada na empresa
    if config_agenda and getattr(config_agenda, 'tolerancia_atraso_minutos', 0) > 0:
        return int(config_agenda.tolerancia_atraso_minutos)

    # 2. Regra Secundaria (Fallback): Soma dos intervalos dos serviços
    intervalo_total = 0

    if agendamento and hasattr(agendamento, 'itens') and agendamento.itens:
        for item in agendamento.itens:
            # Tenta obter o serviço associado ao item do agendamento
            servico = getattr(item, 'servico', None)

            # Caso a propriedade no item se chame 'servico_oferecido' ou similar:
            if not servico and hasattr(item, 'servico_oferecido'):
                servico = item.servico_oferecido

            if servico:
                intervalo_total += getattr(servico, 'tempo_intervalo', 0) or 0

    # 3. Retorna a soma dos intervalos acumulados (ou 0 se nenhum serviço tiver intervalo)
    return intervalo_total


@agenda_bp.route('/api/agendamentos/<int:agendamento_id>/marcar-falta', methods=['POST'])
@login_required
def marcar_falta_agendamento(agendamento_id):
    """
    📌 Registra ausência do cliente (falta) no balcão/dashboard.
    Atualiza status para 'ausente_pendente', audita o encerramento e notifica o cliente.
    """
    agora = datetime.now(ZoneInfo('America/Sao_Paulo'))

    agendamento = AghAgendamento.query.get(agendamento_id)
    if not agendamento:
        return jsonify({
            'sucesso': False,
            'mensagem': f'O agendamento #{agendamento_id} não existe no banco de dados.'
        }), 404

    try:
        # 1. Atualiza status principal
        agendamento.status = 'ausente_pendente'
        agendamento.marcado_como_ausente_em = agora
        agendamento.marcado_como_ausente_por_id = current_user.id
        agendamento.updated_at = agora

        # 2. Registra ou atualiza o encerramento do agendamento
        encerramento = AghAgendamentoEncerramento.query.filter_by(agendamento_id=agendamento.id).first()
        prof_id = getattr(agendamento, 'profissional_id', None) or getattr(agendamento, 'colaborador_contrato_id', None)

        if not encerramento:
            encerramento = AghAgendamentoEncerramento(
                agendamento_id=agendamento.id,
                empresa_id=agendamento.empresa_id,
                colaborador_contrato_id=prof_id
            )
            db.session.add(encerramento)

        encerramento.motivo_cancelamento = 'Cliente ausente / Não compareceu'
        encerramento.cancelado_por_id = current_user.id
        encerramento.data_cancelamento = agora

        db.session.commit()

        # 3. Disparo de Notificação (Bloco Isolado)
        try:
            AghNotificacao.criar_notificacao(
                empresa_id=agendamento.empresa_id,
                usuario_id=str(agendamento.cliente_id),
                titulo="Ausência Registrada",
                mensagem=f"Seu agendamento das {agendamento.data_hora_inicio.strftime('%H:%M')} foi marcado como ausente.",
                tipo="ausencia",
                papel="cliente"
            )
        except Exception as e_notif:
            current_app.logger.warning(f"Falha ao enviar notificação de falta para agendamento {agendamento.id}: {e_notif}")

        return jsonify({
            'sucesso': True,
            'mensagem': 'Falta registrada com sucesso.',
            'agendamento_id': agendamento.id,
            'status': agendamento.status
        }), 200

    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Erro ao registrar falta no agendamento {agendamento_id}: {e}")
        return jsonify({
            'sucesso': False,
            'mensagem': f'Erro ao gravar no banco de dados: {str(e)}'
        }), 500


@agenda_bp.route('/api/agendamentos/<int:agendamento_id>/marcar-ausente-pendente', methods=['POST'])
@login_required
def marcar_ausente_pendente(agendamento_id):
    """
    📌 SINALIZAÇÃO TEMPORÁRIA: Cliente atrasou, mas a falta ainda não foi efetivada.
    """
    agora = datetime.now(ZoneInfo('America/Sao_Paulo'))
    agendamento = AghAgendamento.query.get_or_404(agendamento_id)

    agendamento.status = 'ausente_pendente'
    agendamento.marcado_como_ausente_em = agora
    agendamento.updated_at = agora

    db.session.commit()
    return jsonify({'sucesso': True, 'status': 'ausente_pendente'})


@agenda_bp.route('/api/agendamentos/<int:agendamento_id>/marcar-falta', methods=['POST'])
@login_required
def marcar_falta_efetiva(agendamento_id):
    """
    📌 EFETIVAÇÃO DEFINITIVA DA FALTA (Balcão / API)
    Muda status para 'falta', registra encerramento auditado,
    grava no histórico de presença do cliente e envia notificação.
    """
    agora = datetime.now(ZoneInfo('America/Sao_Paulo'))

    agendamento = AghAgendamento.query.get(agendamento_id)
    if not agendamento:
        return jsonify({
            'sucesso': False,
            'mensagem': f'O agendamento #{agendamento_id} não existe no banco de dados.'
        }), 404

    try:
        # 1. Status definitivo
        agendamento.status = 'falta'
        agendamento.marcado_como_ausente_em = agora
        agendamento.marcado_como_ausente_por_id = current_user.id
        agendamento.updated_at = agora

        # 2. Encerramento Auditado
        encerramento = AghAgendamentoEncerramento.query.filter_by(agendamento_id=agendamento.id).first()
        prof_id = getattr(agendamento, 'profissional_id', None) or getattr(agendamento, 'colaborador_contrato_id', None)

        if not encerramento:
            encerramento = AghAgendamentoEncerramento(
                agendamento_id=agendamento.id,
                empresa_id=agendamento.empresa_id,
                colaborador_contrato_id=prof_id
            )
            db.session.add(encerramento)

        encerramento.motivo_cancelamento = 'Cliente ausente / Não compareceu'
        encerramento.cancelado_por_id = current_user.id
        encerramento.data_cancelamento = agora

        # 3. Histórico de Presença - Ausência Definitiva
        if getattr(agendamento, 'cliente_id', None):
            historico_presenca = AghHistoricoPresenca(
                estabelecimento_id=agendamento.empresa_id,
                cliente_id=agendamento.cliente_id,
                agendamento_id=agendamento.id,
                tipo_evento='no_show',  # Alinhado à docstring da Model
                data_hora_agendada=agendamento.data_hora_inicio,
                data_hora_evento=agora,
                desvio_minutos=0,
                creditos_pontualidade=0.00,
                motivo='Cliente não compareceu ao horário agendado (Falta assinalada no balcão).'
            )
            db.session.add(historico_presenca)

        # 4. Notificação
        try:
            AghNotificacao.criar_notificacao(
                empresa_id=agendamento.empresa_id,
                usuario_id=str(agendamento.cliente_id),
                titulo="Ausência Registrada",
                mensagem=f"Seu agendamento das {agendamento.data_hora_inicio.strftime('%H:%M')} foi assinalado como não comparecimento.",
                tipo="ausencia",
                papel="cliente"
            )
        except Exception as e_notif:
            current_app.logger.warning(f"Falha ao enviar notificação de falta para agendamento {agendamento.id}: {e_notif}")

        return jsonify({
            'sucesso': True,
            'mensagem': 'Falta efetivada com sucesso.',
            'agendamento_id': agendamento.id,
            'status': agendamento.status
        }), 200

    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Erro ao registrar falta no agendamento {agendamento_id}: {e}")
        return jsonify({
            'sucesso': False,
            'mensagem': f'Erro ao gravar no banco de dados: {str(e)}'
        }), 500


def obter_memoria_cliente(cliente_id, empresa_id):
    """Retorna as notas de encerramento passadas do cliente com suas respetivas datas."""
    return (
        db.session.query(
            AghAgendamentoEncerramento.observacoes,
            AghAgendamentoEncerramento.data_hora_fim_real,
        )
        .join(
            AghAgendamento,
            AghAgendamentoEncerramento.agendamento_id == AghAgendamento.id,
        )
        .filter(
            AghAgendamento.cliente_id == cliente_id,
            AghAgendamentoEncerramento.empresa_id == empresa_id,
            AghAgendamentoEncerramento.observacoes.isnot(None),
            AghAgendamentoEncerramento.observacoes != '',
        )
        .order_by(AghAgendamentoEncerramento.data_hora_fim_real.desc())
        .all()
    )


@agenda_bp.route('/empresa/<int:empresa_id>/agendamentos/<int:agendamento_id>/iniciar', methods=['POST'])
@agenda_bp.route('/empresa/<int:empresa_id>/agendamentos/<int:agendamento_id>/iniciar/', methods=['POST'])
def iniciar_atendimento(empresa_id, agendamento_id):
    agendamento = AghAgendamento.query.get_or_404(agendamento_id)

    # Se quiser pegar os dados do payload JSON no Flask (opcional):
    # dados = request.get_json() or {}
    # item_id_enviado = dados.get('agendamento_item_id')

    # Busca o primeiro item do agendamento que ainda não foi iniciado/finalizado
    item = AghAgendamentoItem.query.filter(
        AghAgendamentoItem.agendamento_id == agendamento.id,
        ~AghAgendamentoItem.status_item.in_(['finalizado', 'concluido', 'concluído', 'cancelado'])
    ).first()

    if not item:
        if agendamento.status in ['agendado', 'confirmado']:
            agendamento.status = 'em_andamento'
            db.session.commit()
            return jsonify({"sucesso": True, "mensagem": "Atendimento iniciado!"}), 200
        return jsonify({"sucesso": False,
                        "mensagem": "Todos os serviços deste agendamento já foram concluídos ou cancelados."}), 400

    agora = datetime.now()

    # 1. O Item assume a execução
    item.status_item = 'em_andamento'
    if hasattr(item, 'data_hora_inicio_real') and not item.data_hora_inicio_real:
        item.data_hora_inicio_real = agora

    # 2. O Pai muda de estado
    if agendamento.status in ['agendado', 'confirmado']:
        agendamento.status = 'em_andamento'

    db.session.commit()
    return jsonify({"sucesso": True, "mensagem": "Serviço iniciado com sucesso!"}), 200


@agenda_bp.route('/empresa/<int:empresa_id>/agendamentos/<int:agendamento_id>/itens/<int:item_id>/finalizar', methods=['POST'])
@login_required
@requer_nivel(min_nivel=300)
def finalizar_item(empresa_id, agendamento_id, item_id):
    dados = request.get_json(silent=True) or request.form.to_dict()

    resposta, status_code = AghAgendamentoEncerramento.finalizar_item_servico(
        agendamento_id=agendamento_id,
        agendamento_item_id=item_id,
        empresa_id=empresa_id,
        dados_encerramento=dados
    )
    return jsonify(resposta), status_code


@agenda_bp.route('/empresa/<int:empresa_id>/agendamentos/<int:agendamento_id>/marcar-falta', methods=['POST'])
@agenda_bp.route('/atendimento/<int:agendamento_id>/marcar-falta', methods=['POST'])
@login_required
def marcar_falta_cliente(agendamento_id, empresa_id=None):
    try:
        sucesso, mensagem, status_code = registrar_falta_cliente_service(
            agendamento_id=agendamento_id,
            usuario_id=current_user.id,
            empresa_id=empresa_id
        )
        return jsonify({'sucesso': sucesso, 'mensagem': mensagem, 'agendamento_id': agendamento_id}), status_code
    except Exception as e:
        current_app.logger.error(f"[ERRO MARCAR FALTA]: {str(e)}")
        return jsonify({'sucesso': False, 'mensagem': f'Erro interno no servidor: {str(e)}'}), 500


def definir_data_inicial_atendimento(empresa_id):
    """
    Define a data padrão de abertura do agendamento baseando-se unicamente
    no horário de encerramento das atividades da empresa no dia de HOJE.
    """
    tz_br = pytz.timezone('America/Sao_Paulo')
    agora_local = datetime.now(tz_br).replace(tzinfo=None)
    hoje_local = agora_local.date()

    # Mapeamento do dia da semana (1=Dom, 2=Seg, ..., 7=Sáb)
    py_weekday = hoje_local.weekday()
    dia_semana_padrao = 1 if py_weekday == 6 else py_weekday + 2

    # Busca o horário de funcionamento da empresa HOJE
    horarios_hoje = EseHorarioFuncionamento.query.filter_by(
        empresa_id=empresa_id,
        dia_semana=dia_semana_padrao
    ).all()

    # Se a empresa abre hoje, encontra o horário final de encerramento
    if horarios_hoje:
        ultimo_fechamento = max(h.horario_fechamento for h in horarios_hoje)
        limite_expediente_hoje = datetime.combine(hoje_local, ultimo_fechamento)

        # Se o horário atual ainda NÃO ultrapassou o fim do expediente da empresa:
        if agora_local < limite_expediente_hoje:
            return hoje_local

    # Se a empresa não abre hoje OU o expediente de hoje já encerrou,
    # busca o próximo dia em que a empresa possui expediente.
    return buscar_proximo_dia_expediente_empresa(empresa_id, a_partir_de=hoje_local + timedelta(days=1))


def buscar_proximo_dia_expediente_empresa(empresa_id, a_partir_de):
    """
    Varre os dias a partir da data informada até encontrar o próximo dia
    em que a empresa possui expediente cadastrado (e sem exceção de fechamento).
    """
    data_teste = a_partir_de

    # Limite de segurança de 30 dias para evitar loop infinito
    for _ in range(30):
        py_weekday = data_teste.weekday()
        dia_semana_padrao = 1 if py_weekday == 6 else py_weekday + 2

        # Verifica se há exceção de bloqueio cadastrada para este dia
        excecao = EmpresaCalendarioExcecao.query.filter_by(
            empresa_id=empresa_id,
            data_excecao=data_teste,
            trabalha_no_dia=False
        ).first()

        if not excecao:
            # Verifica se a empresa tem horário de funcionamento cadastrado para o dia da semana
            tem_funcionamento = EseHorarioFuncionamento.query.filter_by(
                empresa_id=empresa_id,
                dia_semana=dia_semana_padrao
            ).first()

            if tem_funcionamento:
                return data_teste

        data_teste += timedelta(days=1)

    return a_partir_de


from feedin.modules.agenda.services.agendamento_service import processar_solicitacao_reagendamento

@agenda_bp.route("/api/solicitacao-reagendamento/<int:solicitacao_id>/avaliar", methods=["POST"])
def avaliar_solicitacao_reagendamento(solicitacao_id):
    """Avaliação dos colaboradores para aprovar/recusar pedidos pendentes."""
    data = request.get_json() or {}
    acao = (data.get('acao') or '').lower().strip()
    resposta_colaborador = (data.get('resposta_colaborador') or '').strip()
    colaborador_id = data.get('colaborador_id')
    TZ_BRASIL = ZoneInfo('America/Sao_Paulo')

    if acao not in ['aprovar', 'recusar']:
        return jsonify({'erro': 'Ação inválida. Utilize "aprovar" ou "recusar".'}), 400

    solicitacao = AghSolicitacaoReagendamento.query.get_or_404(solicitacao_id)
    if solicitacao.status_solicitacao != 'pendente':
        return jsonify({'erro': f'Solicitação já encerrada ({solicitacao.status_solicitacao}).'}), 400

    agendamento_atual = AghAgendamento.query.get(solicitacao.agendamento_id)
    if not agendamento_atual:
        return jsonify({'erro': 'Agendamento associado não foi encontrado.'}), 404

    agora_br = datetime.now(TZ_BRASIL).replace(tzinfo=None)
    solicitacao.analisado_por_id = colaborador_id
    solicitacao.analisado_em = agora_br
    solicitacao.resposta_colaborador = resposta_colaborador

    if acao == 'aprovar':
        nova_data_hora = datetime.combine(solicitacao.nova_data, solicitacao.novo_horario)

        sucesso, mensagem, status_retorno = processar_solicitacao_reagendamento(
            agendamento_atual=agendamento_atual,
            nova_data_hora=nova_data_hora,
            empresa=agendamento_atual.empresa,
            justificativa=f"Aprovado por colaborador: {resposta_colaborador}" if resposta_colaborador else solicitacao.justificativa,
            is_colaborador=True,
            novo_profissional_id=solicitacao.novo_profissional_id
        )

        if not sucesso:
            db.session.rollback()
            return jsonify({'erro': mensagem}), 400

        solicitacao.status_solicitacao = 'aprovada'
        novo_agendamento = AghAgendamento.query.filter_by(agendamento_anterior_id=agendamento_atual.id).first()
        if novo_agendamento:
            solicitacao.novo_agendamento_id = novo_agendamento.id

        db.session.commit()
        return jsonify({
            'sucesso': True,
            'status': 'aprovada',
            'mensagem': 'Solicitação aprovada e nova data reagendada com sucesso!'
        })

    else:
        solicitacao.status_solicitacao = 'recusada'
        # Ajustado para usar a nomenclatura padronizada
        if agendamento_atual.status == 'reagendamento_pendente':
            agendamento_atual.status = 'confirmado'

        db.session.commit()
        return jsonify({
            'sucesso': True,
            'status': 'recusada',
            'mensagem': 'Solicitação recusada. O agendamento original permanece mantido.'
        })


@agenda_bp.route('/agendamento/<int:agendamento_id>/modal-reagendar', methods=['GET'])
@login_required  # Ou a verificação de sessão/cliente adequada
def obter_modal_reagendamento(agendamento_id):
    # Busca o agendamento pertencente ao usuário ou empresa
    agendamento = AghAgendamento.query.get_or_404(agendamento_id)

    # Renderiza apenas a partial isolada enviando o objeto agendamento
    return render_template('partials/_modal_reagendamento.html', agendamento=agendamento)


@agenda_bp.route("/api/agendamento/<int:agendamento_id>/reagendar", methods=["POST"])
def api_reagendar_agendamento(agendamento_id):
    print("\n" + "="*70)
    print(f"🚀 [DEBUG ROTA] Requisição recebida para reagendar o ID: {agendamento_id}")
    print(f"📥 [DEBUG ROTA] Payload JSON: {request.get_json()}")
    print(f"👤 [DEBUG ROTA] Sessão -> Tipo: {session.get('user_tipo')}, ID: {session.get('user_id')}")

    data = request.get_json() or {}

    nova_data_str = data.get('data')       # Ex: "2026-08-28"
    novo_horario_str = data.get('horario') # Ex: "14:30"
    novo_profissional_id = data.get('profissional_id')
    justificativa = data.get('justificativa', '').strip()

    is_colaborador = session.get('user_tipo') in ['colaborador', 'admin', 'gestor'] or data.get('is_colaborador', False)

    agendamento = AghAgendamento.query.get_or_404(agendamento_id)
    print(f"📋 [DEBUG ROTA] Agendamento no BD -> ID: {agendamento.id} | Status: '{agendamento.status}' | Início atual: {agendamento.data_hora_inicio}")

    if not nova_data_str or not novo_horario_str:
        print("❌ [DEBUG ROTA] Erro: Data e horário não informados.")
        return jsonify({'erro': 'Data e horário são obrigatórios para realizar o reagendamento.'}), 400

    try:
        nova_data_hora = datetime.strptime(f"{nova_data_str} {novo_horario_str}", '%Y-%m-%d %H:%M')
    except ValueError:
        print("❌ [DEBUG ROTA] Erro: Falha ao converter string de data/hora.")
        return jsonify({'erro': 'Formato de data ou horário inválido.'}), 400

    print(f"🎯 [DEBUG ROTA] Repassando para processar_solicitacao_reagendamento com alvo: {nova_data_hora}")

    # Delega a inteligência de negócios para a função unificada
    sucesso, mensagem, status_retorno = processar_solicitacao_reagendamento(
        agendamento_atual=agendamento,
        nova_data_hora=nova_data_hora,
        empresa=agendamento.empresa,
        justificativa=justificativa,
        is_colaborador=is_colaborador,
        novo_profissional_id=novo_profissional_id
    )

    print(f"🏁 [DEBUG ROTA] Resultado -> Sucesso: {sucesso} | Status Retorno: '{status_retorno}' | Mensagem: {mensagem}")
    print("="*70 + "\n")

    if not sucesso:
        code = 422 if status_retorno == 'requer_justificativa' else 400
        return jsonify({'erro': mensagem, 'status': status_retorno}), code

    return jsonify({
        'sucesso': True,
        'status': status_retorno,
        'mensagem': mensagem
    })


# --------------------------------------------------------------------------
# 2. ROTA DE ENCERRAMENTO (Prontuário + Matriz de Fidelidade)
# --------------------------------------------------------------------------
@agenda_bp.route('/api/agendamento/concluir-item', methods=['POST'])
@agenda_bp.route('/agenda/api/agendamento/concluir-item/', methods=['POST'])
def api_concluir_item_agendamento_direto():
    data = request.get_json(force=True, silent=True) or {}
    agendamento_id = data.get('agendamento_id')
    item_id = data.get('item_id')

    observacao_item = data.get('observacao_item')
    nota_avaliacao = data.get('nota_avaliacao_cliente')
    comentario_avaliacao = data.get('comentario_avaliacao_cliente')
    fim_real_str = data.get('fim_real')

    if not agendamento_id or not item_id:
        return jsonify({'sucesso': False, 'mensagem': 'IDs de agendamento e item são obrigatórios.'}), 400

    agendamento = AghAgendamento.query.get(agendamento_id)
    item = AghAgendamentoItem.query.get(item_id)

    if not agendamento or not item:
        return jsonify({'sucesso': False, 'mensagem': 'Registro não encontrado.'}), 404

    v_empresa = agendamento.empresa_id
    v_usuario = agendamento.beneficiario_id if agendamento.beneficiario_id not in [None, '', 0, '0'] else agendamento.cliente_id

    tz_sp = ZoneInfo('America/Sao_Paulo')
    agora_sp = datetime.now(tz_sp)

    data_hora_fim = agora_sp
    if fim_real_str:
        try:
            data_hora_fim = datetime.fromisoformat(fim_real_str.replace('Z', '+00:00')).astimezone(tz_sp)
        except Exception:
            pass

    try:
        # 1. Marca o ITEM individual como 'finalizado'
        item.status_item = 'finalizado'
        item.data_hora_fim_real = data_hora_fim
        if observacao_item:
            item.observacao = observacao_item

        # Garante a atualização na sessão antes da contagem
        db.session.flush()

        valor_item = float(getattr(item, 'preco_unitario', 0.0) or 0.0)

        encerramento = AghAgendamentoEncerramento.query.filter_by(
            agendamento_id=agendamento_id,
            agendamento_item_id=item_id
        ).first()

        if not encerramento:
            encerramento = AghAgendamentoEncerramento(
                agendamento_id=agendamento_id,
                agendamento_item_id=item_id
            )
            db.session.add(encerramento)

        encerramento.empresa_id = v_empresa
        encerramento.usuario_id = str(v_usuario).strip() if v_usuario is not None else None
        encerramento.colaborador_contrato_id = getattr(item, 'profissional_id', None) or getattr(item, 'colaborador_id_contrato', None)
        encerramento.data_hora_inicio_real = item.data_hora_inicio_real or agora_sp
        encerramento.data_hora_fim_real = data_hora_fim
        encerramento.data_hora_encerramento = agora_sp
        encerramento.valor_total = valor_item

        if hasattr(encerramento, 'nota_avaliacao'):
            encerramento.nota_avaliacao = int(nota_avaliacao) if nota_avaliacao else None
        if hasattr(encerramento, 'comentario_avaliacao'):
            encerramento.comentario_avaliacao = comentario_avaliacao

        # 2. Conta os itens restantes do agendamento que ainda NÃO foram 'finalizados'
        itens_pendentes = AghAgendamentoItem.query.filter(
            AghAgendamentoItem.agendamento_id == agendamento_id,
            db.func.lower(AghAgendamentoItem.status_item) != 'finalizado'
        ).count()

        comanda_pronta = (itens_pendentes == 0)

        # 3. Atualiza o status do AGENDAMENTO geral
        if comanda_pronta:
            # Todos os itens foram finalizados na cadeira -> Agendamento vai para 'finalizado' (Aguardando Caixa)
            agendamento.status = 'finalizado'
        else:
            # Ainda existem itens em execução na cadeira -> Agendamento segue em 'em_andamento'
            agendamento.status = 'em_andamento'

        db.session.commit()

        print(f"✅ [ITEM FINALIZADO] Agendamento: {agendamento_id} | Status Agendamento: {agendamento.status} | Pendentes: {itens_pendentes} | Comanda Pronta: {comanda_pronta}")

        return jsonify({
            'sucesso': True,
            'mensagem': 'Serviço finalizado na cadeira com sucesso!',
            'comanda_pronta': comanda_pronta,
            'exibir_comanda': comanda_pronta,
            'agendamento_id': agendamento_id,
            'valor_total': valor_item
        }), 200

    except Exception as e:
        db.session.rollback()
        import traceback
        traceback.print_exc()
        return jsonify({'sucesso': False, 'mensagem': f'Erro ao finalizar item: {str(e)}'}), 500


def calcular_regras_reagendamento(data_hora_original: datetime, data_hora_solicitacao: datetime = None):
    """
    Calcula as janelas e limites de reagendamento com base na antecedência de 2 horas.
    """
    tz_sp = ZoneInfo('America/Sao_Paulo')

    if not data_hora_solicitacao:
        data_hora_solicitacao = datetime.now(tz_sp)

    if data_hora_original.tzinfo is None:
        data_hora_original = data_hora_original.replace(tzinfo=tz_sp)

    # ⏱️ 1. Verifica a antecedência da solicitação em relação ao horário agendado
    horas_antecedencia = (data_hora_original - data_hora_solicitacao).total_seconds() / 3600.0

    # 🎯 CENÁRIO A: Reagendamento Preventivo (≥ 2 horas antes)
    if horas_antecedencia >= 2.0:
        limite_dias = 30
        data_limite_maxima = data_hora_original + timedelta(dias=30)
        requer_justificativa = False
        tipo_janela = 'preventivo_30_dias'
        mensagem = 'Você tem até 30 dias a partir da data original para reagendar.'

    # 🎯 CENÁRIO B: Em cima da hora (< 2 horas antes ou até a data limite de 7 dias)
    else:
        limite_dias = 7
        data_limite_maxima = data_hora_original + timedelta(dias=7)
        tipo_janela = 'emergencia_7_dias'

        # Se a tentativa de reagendar for realizada DENTRO do prazo de 7 dias
        if data_hora_solicitacao <= data_limite_maxima:
            requer_justificativa = False
            mensagem = 'Reagendamento de emergência: selecione uma data nos próximos 7 dias para não perder sua reserva.'
        else:
            # Passou dos 7 dias sem remarcar: Exige justificativa para análise de exceção
            requer_justificativa = True
            mensagem = 'O prazo de 7 dias para reagendamento expirou. É necessário enviar uma justificativa para análise.'

    return {
        'horas_antecedencia': horas_antecedencia,
        'limite_dias': limite_dias,
        'data_limite_maxima': data_limite_maxima,
        'requer_justificativa': requer_justificativa,
        'tipo_janela': tipo_janela,
        'mensagem': mensagem
    }


@agenda_bp.route('/comprovante-admissao/<int:contrato_id>', methods=['GET'])
@login_required
def baixar_comprovante_admissao(contrato_id):
    """
    Permite que o colaborador logado no módulo Agenda baixe ou
    visualize seu próprio comprovante de admissão em PDF.
    """
    contrato = ColaboradorContrato.query.get_or_404(contrato_id)

    # Validação de Segurança: O contrato precisa pertencer ao colaborador logado
    usuario_uuid = str(getattr(current_user, 'id', None))
    e_dono_do_contrato = (contrato.id_cadastro_cliente and str(contrato.id_cadastro_cliente) == usuario_uuid)

    if not e_dono_do_contrato:
        abort(403)

    # Identificação do nome da empresa/local
    nome_empresa = "Empresa"
    if hasattr(contrato, 'local_trabalho') and contrato.local_trabalho:
        nome_empresa = getattr(contrato.local_trabalho, 'nome_fantasia', None) or getattr(contrato.local_trabalho, 'razao_social', 'Empresa')
    elif hasattr(contrato, 'empresa') and contrato.empresa:
        nome_empresa = getattr(contrato.empresa, 'nome_fantasia', None) or getattr(contrato.empresa, 'razao_social', 'Empresa')

    nome_colaborador = getattr(contrato, 'nome', getattr(current_user, 'nome', 'Colaborador'))
    hash_validacao = f"ADM-{contrato.id}-{contrato.id_local}-{int(datetime.now().timestamp())}"

    # Renderiza o template do comprovante PDF
    html_string = render_template(
        'pdf/comprovante_admissao.html',
        contrato=contrato,
        nome_colaborador=nome_colaborador,
        nome_empresa=nome_empresa,
        hash_validacao=hash_validacao,
        data_emissao=datetime.now().strftime('%d/%m/%Y às %H:%M')
    )

    # Gera o PDF direto na memória via WeasyPrint
    pdf_bytes = HTML(string=html_string).write_pdf()

    # Define se faz o download imediato ou abre no navegador
    modo = request.args.get('modo', 'download')
    disposition = 'inline' if modo == 'visualizar' else f'attachment; filename="Comprovante_Admissao_{contrato.id}.pdf"'

    response = make_response(pdf_bytes)
    response.headers['Content-Type'] = 'application/pdf'
    response.headers['Content-Disposition'] = disposition
    return response


def expirar_rascunhos_obsoletos():
    """Libera horários e marca como expirados os rascunhos cujo tempo estourou."""
    agora = datetime.utcnow()
    rascunhos_expirados = AghAgendamentoRascunho.query.filter(
        AghAgendamentoRascunho.status.in_(['servicos_selecionados', 'horario_reservado']),
        AghAgendamentoRascunho.expira_em <= agora
    ).all()

    for rascunho in rascunhos_expirados:
        rascunho.status = 'expirado'

    db.session.commit()


def expirar_rascunhos_obsoletos():
    """Libera horários e marca como expirados os rascunhos cujo tempo estourou."""
    agora = datetime.utcnow()
    rascunhos_expirados = AghAgendamentoRascunho.query.filter(
        AghAgendamentoRascunho.status.in_(['servicos_selecionados', 'horario_reservado']),
        AghAgendamentoRascunho.expira_em <= agora
    ).all()

    for rascunho in rascunhos_expirados:
        rascunho.status = 'expirado'

    db.session.commit()


from datetime import date, datetime
from flask import render_template, request
from sqlalchemy import asc


@agenda_bp.route('/agenda', methods=['GET'])
# @login_required # Ative se usar Flask-Login
def visualizar_agenda():
    # -------------------------------------------------------------------------
    # 1. AUTENTICAÇÃO REAL
    # -------------------------------------------------------------------------
    usuario_atual = current_user
    empresa_id_atual = getattr(usuario_atual, 'empresa_id', 1)

    # Verificação de Administrador (Nível 999 ou flag e_admin)
    nivel = getattr(usuario_atual, 'nivel_acesso', 0)
    e_admin = (nivel == 999) or getattr(usuario_atual, 'e_admin', False)

    # -------------------------------------------------------------------------
    # 2. TRATAMENTO DA DATA
    # -------------------------------------------------------------------------
    data_str = request.args.get('data')
    if data_str:
        try:
            data_filtro = datetime.strptime(data_str, '%Y-%m-%d').date()
        except ValueError:
            data_filtro = date.today()
    else:
        data_filtro = date.today()

    # -------------------------------------------------------------------------
    # 3. CONSULTA DOS AGENDAMENTOS (COM JOIN MULTI-PROFISSIONAL)
    # -------------------------------------------------------------------------
    inicio_do_dia = datetime.combine(data_filtro, time.min)
    fim_do_dia = datetime.combine(data_filtro, time.max)

    query = AghAgendamento.query.filter(
        AghAgendamento.empresa_id == empresa_id_atual,
        AghAgendamento.data_hora_inicio >= inicio_do_dia,
        AghAgendamento.data_hora_inicio <= fim_do_dia,
    )

    # Se NÃO for Admin, restringe usando o campo correto: colaborador_id_contrato nos itens
    if not e_admin:
        # Pega o ID do contrato/profissional vinculado ao usuário logado
        prof_id_logado = getattr(usuario_atual, 'profissional_id', None) or getattr(usuario_atual,
                                                                                    'colaborador_id_contrato', None)

        query = query.join(AghAgendamento.itens).filter(
            AghAgendamentoItem.colaborador_id_contrato == prof_id_logado
        ).distinct()  # Evita duplicatas caso o agendamento tenha múltiplos itens do mesmo profissional

    # Ordenação cronológica pura por data_hora_inicio
    agendamentos_raw = query.order_by(asc(AghAgendamento.data_hora_inicio)).all()

    # -------------------------------------------------------------------------
    # 4. MONTAGEM DA GRADE PARA O JINJA (TRATANDO MULTI-PROFISSIONAIS E ITENS)
    # -------------------------------------------------------------------------
    grade_slots = []
    for agend in agendamentos_raw:
        prof_nomes = []
        prof_ids = []
        servicos_nomes = []

        # Varre os itens do agendamento para extrair os profissionais e serviços reais
        itens_lista = getattr(agend, 'itens', [])
        for item in itens_lista:
            # Extração segura do nome do profissional a partir do item
            colab = getattr(item, 'colaborador_contrato', None) or getattr(item, 'colaborador', None)
            if colab:
                nome_colab = getattr(colab, 'nome', None)
                if not nome_colab and hasattr(colab, 'usuario') and colab.usuario:
                    nome_colab = colab.usuario.nome
                if nome_colab and nome_colab not in prof_nomes:
                    prof_nomes.append(nome_colab)

            if item.colaborador_id_contrato and str(item.colaborador_id_contrato) not in prof_ids:
                prof_ids.append(str(item.colaborador_id_contrato))

            # Extração segura do nome do serviço do item
            srv_nome = getattr(item, 'nome_servico', None) or (
                item.servico.nome if getattr(item, 'servico', None) else None)
            if srv_nome and srv_nome not in servicos_nomes:
                servicos_nomes.append(srv_nome)

        prof_nome_str = ", ".join(prof_nomes) if prof_nomes else 'Não especificado'
        prof_id_str = prof_ids[0] if prof_ids else ''
        servico_nome_str = " + ".join(servicos_nomes) if servicos_nomes else 'Serviço não especificado'

        hora_inicio_str = (
            agend.data_hora_inicio.strftime('%H:%M')
            if agend.data_hora_inicio
            else '--:--'
        )

        grade_slots.append({
            'id': str(agend.id),
            'hora_inicio': hora_inicio_str,
            'cliente_nome': getattr(agend, 'cliente_nome', None) or 'Cliente não informado',
            'servico_nome': servico_nome_str,
            'status_slug': getattr(agend, 'status_slug', 'agendado'),
            'profissional_id': prof_id_str,
            'profissional_nome': prof_nome_str,
        })

    # -------------------------------------------------------------------------
    # 5. LISTA REAL DE PROFISSIONAIS PARA O FILTRO DA TELA
    # -------------------------------------------------------------------------
    profissionais_filtro = []
    if e_admin:
        profissionais_db = ColaboradorContrato.query.filter_by(
            empresa_id=empresa_id_atual, ativo=True
        ).all()

        for prof in profissionais_db:
            nome = getattr(prof, 'nome', None)
            if not nome and hasattr(prof, 'usuario') and prof.usuario:
                nome = prof.usuario.nome

            profissionais_filtro.append({
                'id': str(prof.id).lower(),
                'nome': nome or f'Profissional #{prof.id}',
            })

    # -------------------------------------------------------------------------
    # 6. RENDERIZAÇÃO
    # -------------------------------------------------------------------------
    return render_template(
        'agenda/dashboard_empresa.html',
        grade=grade_slots,
        e_admin=e_admin,
        profissionais=profissionais_filtro,
        data_selecionada=data_filtro.strftime('%Y-%m-%d'),
        cor_empresa='#0d6efd',
    )

from feedin.modules.auth.models import ModVinculoModulo  # Importe o modelo de vínculo


@agenda_bp.route('/api/grade-agendamentos', methods=['GET'])
@login_required
def carregar_grade_agendamentos():
    data_str = request.args.get('data')
    try:
        data_selecionada = datetime.strptime(data_str, '%Y-%m-%d').date() if data_str else date.today()
    except ValueError:
        data_selecionada = date.today()

    eh_admin = current_user.tem_permissao('admin_agenda') or getattr(current_user, 'is_admin', False)

    query = db.session.query(AghAgendamentoItem).join(AghAgendamento).filter(
        db.func.date(AghAgendamentoItem.data_hora_inicio) == data_selecionada
    )

    # Filtro de profissional (Aceita string UUID via synonym)
    if eh_admin:
        colaborador_filtro_id = request.args.get('profissional_id', type=str)
        if colaborador_filtro_id and colaborador_filtro_id.strip():
            query = query.filter(AghAgendamentoItem.profissional_id == colaborador_filtro_id.strip())
    else:
        colaborador_id_usuario = getattr(current_user, 'colaborador_contrato_id', None)
        if colaborador_id_usuario:
            query = query.filter(AghAgendamentoItem.profissional_id == str(colaborador_id_usuario).strip())

    itens = query.order_by(
        AghAgendamentoItem.ordem_execucao.asc(),
        AghAgendamentoItem.data_hora_inicio.asc()
    ).all()

    itens_json = []
    for item in itens:
        item_dict = item.to_dict()

        agendamento = item.agendamento
        cliente = agendamento.cliente if agendamento else None

        foto_cliente_url = None
        inicial = "C"

        if cliente and getattr(cliente, 'id', None):
            foto_cliente_url, inicial, _ = resolver_foto_cliente_agenda(cliente.id)

        # Injeta identificadores e dados visuais completos no dicionário do item
        item_dict['cliente_id'] = cliente.id if cliente else None
        item_dict['cliente_foto'] = foto_cliente_url
        item_dict['cliente_inicial'] = inicial

        itens_json.append(item_dict)

    return jsonify({
        "exibir_filtro_admin": eh_admin,
        "itens": itens_json
    })

def resolver_nome_profissional(prof_obj) -> str:
    """
    Extrai o nome do profissional navegando pelos relacionamentos de ColaboradorContrato.
    Tolera objetos nulos e falhas de carregamento de relacionamentos.
    """
    if not prof_obj:
        return "Profissional não informado"

    # 1. Tenta obter diretamente via cadastro_modulo (relacionamento padrão)
    if hasattr(prof_obj, 'cadastro_modulo') and prof_obj.cadastro_modulo:
        # Se houver campo 'nome_social' ou 'nome' no módulo de cadastro
        nome = getattr(prof_obj.cadastro_modulo, 'nome_social', None) or getattr(prof_obj.cadastro_modulo, 'nome', None)
        if nome:
            return nome.strip()

    # 2. Tenta campos de nome direto no próprio objeto prof_obj
    for campo in ['nome_social', 'nome', 'nome_completo', 'razao_social']:
        if hasattr(prof_obj, campo):
            val = getattr(prof_obj, campo)
            if val:
                return str(val).strip()

    # 3. Fallback caso possua apenas ID
    if hasattr(prof_obj, 'id'):
        return f"Profissional #{prof_obj.id}"

    return "Profissional Indefinido"


@agenda_bp.route('/agendamento/<int:agendamento_id>/reorganizar_itens', methods=['POST'])
@login_required
def reorganizar_itens_agendamento(agendamento_id):
    """
    Recebe uma lista com a nova ordem e modo de execução dos itens da comanda.
    Exemplo JSON esperado:
    {
        "itens": [
            {"item_id": 105, "ordem_execucao": 1, "modo_execucao": "sequencial"},
            {"item_id": 106, "ordem_execucao": 2, "modo_execucao": "simultaneo"}
        ]
    }
    """
    data = request.get_json() or {}
    itens_payload = data.get('itens', [])

    if not itens_payload:
        return jsonify({'sucesso': False, 'mensagem': 'Nenhum item informado.'}), 400

    try:
        for payload in itens_payload:
            item_db = AghAgendamentoItem.query.filter_by(
                id=payload['item_id'],
                agendamento_id=agendamento_id
            ).first()

            if item_db:
                item_db.ordem_execucao = int(payload.get('ordem_execucao', 1))
                item_db.modo_execucao = payload.get('modo_execucao', 'sequencial')

                # Se mudou o profissional responsável na reunião técnica
                if 'profissional_id' in payload:
                    item_db.profissional_id = payload['profissional_id']

        db.session.commit()
        return jsonify({'sucesso': True, 'mensagem': 'Ordem e slots atualizados com sucesso!'})

    except Exception as e:
        db.session.rollback()
        return jsonify({'sucesso': False, 'mensagem': f'Erro ao atualizar: {str(e)}'}), 500


@agenda_bp.route('/agendamento/<int:agendamento_id>/solicitar_reordenacao', methods=['POST'])
@login_required
def solicitar_reordenacao(agendamento_id):
    """
    Registra uma proposta de reordenamento.
    Se o usuario for Gestor (nível >= 600), aplica imediatamente.
    Se for Colaborador, notifica os envolvidos e aguarda aceite.
    """
    data = request.get_json() or {}
    itens_propostos = data.get('itens', [])  # [{"item_id": 1, "ordem_execucao": 2, "modo_execucao": "simultaneo"}]

    if not itens_propostos:
        return jsonify({'sucesso': False, 'mensagem': 'Nenhum item informado para alteração.'}), 400

    agendamento = AghAgendamento.query.get_or_404(agendamento_id)

    # Identifica o contrato do usuário atual nesta empresa
    contrato_atual = ColaboradorContrato.query.filter_by(
        id_local=agendamento.empresa_id,
        id_cadastro_cliente=str(getattr(current_user, 'uuid', getattr(current_user, 'id', ''))).strip().lower(),
        status_profissional='ativo'
    ).first()

    e_gestor = (contrato_atual and contrato_atual.papel_nivel >= 600) or getattr(current_user, 'is_admin', False)

    # 👔 CASO 1: SE FOR GESTOR, APLICA DIRETO
    if e_gestor:
        aplicar_reordenacao_bd(agendamento_id, itens_propostos)
        return jsonify({
            'sucesso': True,
            'requer_aceite': False,
            'mensagem': 'Reorganização aprovada e aplicada pelo Gestor!'
        })

    # 👤 CASO 2: COLABORADOR -> IDENTIFICA PROFISSIONAIS AFETADOS
    # Coleta todos os colaboradores que possuem itens nesta comanda (exceto o próprio solicitante)
    profissionais_afetados = set()
    for item in agendamento.itens:
        if item.profissional_id and item.profissional_id != contrato_atual.id:
            profissionais_afetados.add(item.profissional_id)

    # Se não houver outros colaboradores envolvidos (apenas o próprio solicitante em mais de 1 item)
    if not profissionais_afetados:
        aplicar_reordenacao_bd(agendamento_id, itens_propostos)
        return jsonify({
            'sucesso': True,
            'requer_aceite': False,
            'mensagem': 'Ajuste em seus próprios itens aplicado com sucesso!'
        })

    # Cria a solicitação pendente de aprovação dos colegas
    solicitacao = AghReordenacaoSolicitada(
        agendamento_id=agendamento_id,
        solicitante_id=contrato_atual.id,
        proposta_json=itens_propostos,
        profissionais_pendentes_ids=list(profissionais_afetados),
        status='pendente'
    )

    db.session.add(solicitacao)
    db.session.commit()

    return jsonify({
        'sucesso': True,
        'requer_aceite': True,
        'solicitacao_id': solicitacao.id,
        'mensagem': 'Solicitação de reprogramação enviada aos colaboradores envolvidos.'
    })


def aplicar_reordenacao_bd(agendamento_id, itens_propostos):
    """Função utilitária que grava as alterações finais no banco."""
    for prop in itens_propostos:
        item_db = AghAgendamentoItem.query.filter_by(id=prop['item_id'], agendamento_id=agendamento_id).first()
        if item_db:
            item_db.ordem_execucao = int(prop.get('ordem_execucao', 1))
            item_db.modo_execucao = prop.get('modo_execucao', 'sequencial')
    db.session.commit()


@agenda_bp.route('/reordenacao/<int:solicitacao_id>/responder', methods=['POST'])
@login_required
def responder_solicitacao_reordenacao(solicitacao_id):
    """
    Permite que o colaborador afetado aceite ou recuse a mudança de horários/sequência.
    """
    data = request.get_json() or {}
    resposta = data.get('resposta')  # 'aceitar' ou 'rejeitar'

    solicitacao = AghReordenacaoSolicitada.query.get_or_404(solicitacao_id)
    if solicitacao.status != 'pendente':
        return jsonify({'sucesso': False, 'mensagem': 'Esta solicitação não está mais pendente.'}), 400

    # Localiza o contrato do usuário que está respondendo
    contrato_atual = ColaboradorContrato.query.filter_by(
        id_local=solicitacao.agendamento.empresa_id,
        id_cadastro_cliente=str(getattr(current_user, 'uuid', getattr(current_user, 'id', ''))).strip().lower(),
        status_profissional='ativo'
    ).first()

    if not contrato_atual or contrato_atual.id not in solicitacao.profissionais_pendentes_ids:
        return jsonify({'sucesso': False, 'mensagem': 'Você não tem pendência de autorização nesta proposta.'}), 403

    if resposta == 'rejeitar':
        solicitacao.status = 'rejeitado'
        db.session.commit()
        return jsonify({'sucesso': True, 'mensagem': 'Proposta de alteração de horário foi recusada.'})

    elif resposta == 'aceitar':
        # Remove este profissional da lista de pendências
        pendentes = [p_id for p_id in solicitacao.profissionais_pendentes_ids if p_id != contrato_atual.id]
        solicitacao.profissionais_pendentes_ids = pendentes

        # Se todos os envolvidos já deram o 'de acordo'
        if len(pendentes) == 0:
            solicitacao.status = 'aprovado'
            # Aplica a reorganização na tabela oficial AghAgendamentoItem
            aplicar_reordenacao_bd(solicitacao.agendamento_id, solicitacao.proposta_json)
            mensagem_retorno = 'Todos os envolvidos aceitaram. Horários e sequência atualizados!'
        else:
            mensagem_retorno = 'Seu aceite foi registrado. Aguardando demais colaboradores.'

        db.session.commit()
        return jsonify({'sucesso': True, 'mensagem': mensagem_retorno})


agenda_bp = Blueprint('agenda_bp', __name__)

def obter_data_hora_atual():
    """Helper interno para obter fuso local ou UTC desacoplado."""
    if 'obter_hora_local' in globals():
        return obter_hora_local().replace(tzinfo=None)
    return datetime.now(timezone.utc).replace(tzinfo=None)


# --------------------------------------------------------------------------
# 1. ROTA DE CANCELAMENTO (Auditada + AghHistoricoPresenca)
# --------------------------------------------------------------------------
@agenda_bp.route('/agendamento/<int:agendamento_id>/cancelar', methods=['POST'])
def cancelar_agendamento(agendamento_id):
    agendamento = (
        AghAgendamento.query.options(selectinload(AghAgendamento.itens))
        .filter_by(id=agendamento_id)
        .first()
    )

    if not agendamento:
        return jsonify({'sucesso': False, 'mensagem': 'Agendamento não encontrado.'}), 404

    # Identificação do Cliente Logado
    id_cliente_logado = None
    if hasattr(current_user, 'cliente') and current_user.cliente:
        id_cliente_logado = current_user.cliente.id
    elif isinstance(current_user, ModCadastroCliente):
        id_cliente_logado = current_user.id
    else:
        cliente_obj = ModCadastroCliente.query.filter_by(usuario_id=current_user.id).first()
        if cliente_obj:
            id_cliente_logado = cliente_obj.id

    is_cliente = (id_cliente_logado is not None) and (agendamento.cliente_id == id_cliente_logado)

    has_role_func = getattr(current_user, 'has_role', lambda r: False)
    is_admin_ou_staff = any(has_role_func(role) for role in ['admin', 'gestor', 'colaborador'])

    if not (is_cliente or is_admin_ou_staff):
        return jsonify({'sucesso': False, 'mensagem': 'Você não tem permissão para cancelar este agendamento.'}), 403

    if agendamento.status == 'cancelado':
        return jsonify({'sucesso': False, 'mensagem': 'Este agendamento já se encontra cancelado.'}), 400

    agora_local = obter_data_hora_atual()

    # Validação Temporal para Clientes
    if is_cliente:
        if agora_local >= agendamento.data_hora_inicio:
            return jsonify({'sucesso': False, 'mensagem': 'Não é possível cancelar um agendamento cujo horário já passou.'}), 400

        horas_limite = getattr(agendamento.empresa, 'horas_limite_cancelamento', 2) or 2
        limite_cancelamento = agendamento.data_hora_inicio - timedelta(hours=horas_limite)

        if agora_local > limite_cancelamento:
            return jsonify({
                'sucesso': False,
                'mensagem': f'Cancelamento direto permitido apenas com até {horas_limite}h de antecedência. Entre em contato com o estabelecimento.'
            }), 400

    data = request.get_json() or {}
    motivo_cat = data.get('motivo_categoria', 'desistencia')
    motivo_det = data.get('motivo_detalhado', '').strip()

    try:
        data_cancelamento = agora_local

        # 1. Atualiza Agendamento Principal e Itens
        agendamento.status = 'cancelado'
        agendamento.atualizado_em = data_cancelamento

        for item in agendamento.itens:
            item.status = 'cancelado'
            if hasattr(item, 'atualizado_em'):
                item.atualizado_em = data_cancelamento

        # 2. Define Origem
        if is_cliente:
            origem = 'cliente'
        elif has_role_func('gestor') or has_role_func('admin'):
            origem = 'gestor'
        else:
            origem = 'colaborador'

        valor_pago = getattr(agendamento, 'valor_pago', 0.00) or 0.00
        requer_reembolso = valor_pago > 0

        # 3. Registro Auditado em AghCancelamento
        novo_cancelamento = AghCancelamento(
            agendamento_id=agendamento.id,
            empresa_id=agendamento.empresa_id,
            solicitante_id=str(current_user.id),
            origem_solicitacao=origem,
            motivo_categoria=motivo_cat,
            motivo_detalhado=motivo_det,
            valor_pago_momento=valor_pago,
            requer_ressarcimento=requer_reembolso,
            status_ressarcimento='pendente' if requer_reembolso else 'nao_aplicavel',
            solicitado_em=data_cancelamento,
            criado_em=data_cancelamento
        )
        db.session.add(novo_cancelamento)

        # 4. Registro no Histórico de Presença (Prontuário/Score do Cliente)
        historico_cancelamento = AghHistoricoPresenca(
            estabelecimento_id=agendamento.empresa_id,
            cliente_id=agendamento.cliente_id,
            agendamento_id=agendamento.id,
            tipo_evento='cancelamento_cliente' if origem == 'cliente' else 'cancelamento_estabelecimento',
            data_hora_agendada=agendamento.data_hora_inicio,
            data_hora_evento=data_cancelamento,
            desvio_minutos=0,
            motivo=f"Categoria: {motivo_cat} | Detalhes: {motivo_det or 'Não informado'}"
        )
        db.session.add(historico_cancelamento)

        db.session.commit()
        return jsonify({'sucesso': True, 'mensagem': 'Agendamento e seus serviços associados foram cancelados com sucesso.'}), 200

    except Exception as e:
        db.session.rollback()
        return jsonify({'sucesso': False, 'mensagem': f'Erro ao processar cancelamento: {str(e)}'}), 500


# --------------------------------------------------------------------------
# 3. MODAL DO COLABORADOR / SERVIÇO (Duplo Clique) - ATUALIZADO PARA RATING UNIVERSAL
# --------------------------------------------------------------------------
@agenda_bp.route('/colaborador/<int:usuario_id>/perfil_modal', methods=['GET'])
def perfil_colaborador_modal(usuario_id):
    from feedin.modules.rating.models import AvaliacaoUniversal
    from feedin.modules.empresa.models import ColaboradorContrato  # Ajuste o import do contrato se necessário

    usuario = Usuario.query.get_or_404(usuario_id)

    # Localiza o contrato do colaborador associado a este usuário
    contrato = ColaboradorContrato.query.filter_by(id_usuario=usuario_id, status_profissional='ativo').first()

    media_geral = 5.0
    total_avaliacoes = 0
    media_servico_item = None

    if contrato:
        # A. Média Geral do Profissional utilizando a Tabela Universal de Avaliações
        avaliacoes_colab = AvaliacaoUniversal.query.filter_by(colaborador_contrato_id=contrato.id).all()
        total_avaliacoes = len(avaliacoes_colab)

        if total_avaliacoes > 0:
            soma_notas = sum(a.nota for a in avaliacoes_colab)
            media_geral = round(soma_notas / total_avaliacoes, 1)

        # B. Média por Item de Serviço Específico (opcional via query param ?item_id=123)
        item_id = request.args.get('item_id', type=int)
        if item_id:
            item = AghAgendamentoItem.query.get(item_id)
            if item and hasattr(item, 'servico_id'):
                # Busca avaliações universais originadas na agenda cujo agendamento/item envolva esse serviço e este colaborador
                # Como a AvaliacaoUniversal guarda o origem_id (agendamento_id), podemos cruzar com os itens do agendamento
                avaliacoes_item = db.session.query(AvaliacaoUniversal).join(
                    AghAgendamento, AvaliacaoUniversal.origem_id == AghAgendamento.id
                ).join(
                    AghAgendamentoItem, AghAgendamentoItem.agendamento_id == AghAgendamento.id
                ).filter(
                    AvaliacaoUniversal.colaborador_contrato_id == contrato.id,
                    AghAgendamentoItem.servico_id == item.servico_id
                ).all()

                if avaliacoes_item:
                    media_servico_item = round(sum(a.nota for a in avaliacoes_item) / len(avaliacoes_item), 1)

    # C. Total de Atendimentos Concluídos pelo colaborador
    # (Mantém a contagem real baseada nos itens de agendamento concluídos)
    total_atendimentos = 0
    if contrato:
        total_atendimentos = AghAgendamentoItem.query.filter_by(
            colaborador_id=contrato.id, status='concluido'
        ).count()

    return jsonify({
        'sucesso': True,
        'nome': getattr(usuario, 'nome', 'Colaborador'),
        'nao_empresa_desde': usuario.criado_em.strftime('%d/%m/%Y') if hasattr(usuario,
                                                                               'criado_em') and usuario.criado_em else 'N/A',
        'media_geral': media_geral,
        'media_servico_especifico': media_servico_item,
        'total_avaliacoes': total_avaliacoes,
        'total_atendimentos': total_atendimentos
    }), 200


@agenda_bp.route('/api/agendamento/concluir-processo', methods=['POST'], strict_slashes=False)
@login_required
def concluir_processo():
    """
    Endpoint para concluir itens de serviço ou realizar o encerramento do processo/agendamento.
    """
    data = request.get_json() or {}
    agendamento_id = data.get('agendamento_id')
    item_id = data.get('item_id')

    if not agendamento_id:
        return jsonify({'success': False, 'sucesso': False, 'message': 'ID do agendamento é obrigatório.'}), 400

    agendamento = AghAgendamento.query.get_or_404(agendamento_id)
    agora = datetime.now()

    # 1. Tratamento caso venha um item específico a ser concluído
    if item_id and item_id != 'None':
        for item in agendamento.itens:
            if str(item.id) == str(item_id):
                item.status_item = 'concluido'
                if hasattr(item, 'data_hora_fim_real') and not item.data_hora_fim_real:
                    item.data_hora_fim_real = agora

        # Se todos os itens estiverem concluídos ou cancelados, finaliza o agendamento pai
        itens_pendentes = [i for i in agendamento.itens if getattr(i, 'status_item', None) not in ['concluido', 'cancelado']]
        if not itens_pendentes:
            agendamento.status = 'finalizado'

        db.session.commit()
        return jsonify({
            'success': True,
            'sucesso': True,
            'message': 'Item/Tarefa concluído com sucesso!'
        }), 200

    # 2. Tratamento para conclusão total do agendamento
    try:
        for item in agendamento.itens:
            if getattr(item, 'status_item', None) != 'cancelado':
                item.status_item = 'concluido'
                if hasattr(item, 'data_hora_fim_real') and not item.data_hora_fim_real:
                    item.data_hora_fim_real = agora

        agendamento.status = 'finalizado'
        db.session.commit()

        return jsonify({
            'success': True,
            'sucesso': True,
            'message': 'Processo concluído com sucesso!'
        }), 200

    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Erro ao concluir processo: {str(e)}")
        return jsonify({
            'success': False,
            'sucesso': False,
            'message': f'Erro ao processar a solicitação: {str(e)}'
        }), 500


from flask import jsonify, url_for
from . import agenda_bp  # Ou o nome do seu Blueprint


@agenda_bp.route('/empresa/atendido/<int:agendamento_id>/foto', methods=['GET'])
def obter_foto_atendido(agendamento_id):
    """
    Rota leve para buscar a URL da foto do cliente a partir do agendamento,
    cruzando ModCadastroCliente e ModVinculoModulo com rigidez no slug do módulo.
    """
    # 1. Ponto de partida: Busca o agendamento pai
    agendamento = AghAgendamento.query.get(agendamento_id)
    if not agendamento or not agendamento.cliente_id:
        return jsonify({'sucesso': False, 'mensagem': 'Agendamento ou cliente não encontrado.'}), 404

    url_foto = None
    nome_cliente = "Cliente"

    try:
        # 2. Busca a verdade absoluta em ModCadastroCliente usando o cliente_id do agendamento
        cliente_cadastro = ModCadastroCliente.query.filter_by(id=str(agendamento.cliente_id)).first()

        if cliente_cadastro:
            nome_cliente = getattr(cliente_cadastro, 'nome', 'Cliente')

            # Valida se a conta está ativa antes de buscar vínculo
            if cliente_cadastro.status_conta == 'ativo' and cliente_cadastro.cpf_hash:

                # 3. Define explicitamente o slug do módulo atual da agenda
                modulo_atual_slug = 'agenda'

                # 4. Busca o vínculo estrito usando o método oficial do model que exige: módulo + cpf_hash + email
                vinculo_modulo = ModVinculoModulo.obter_vinculo_cliente(
                    modulo_slug=modulo_atual_slug,
                    cpf_hash=cliente_cadastro.cpf_hash,
                    email=cliente_cadastro.email
                )

                # Se encontrou o vínculo específico deste módulo, extrai a foto correta
                if vinculo_modulo:
                    url_foto = vinculo_modulo.url_foto_perfil
                else:
                    # Fallback opcional caso o e-mail customizado seja diferente, mas o CPF e o módulo batam
                    vinculo_por_cpf = ModVinculoModulo.query.filter_by(
                        modulo_slug=modulo_atual_slug,
                        cpf_hash=cliente_cadastro.cpf_hash,
                        ativo=True
                    ).first()

                    if vinculo_por_cpf:
                        url_foto = vinculo_por_cpf.url_foto_perfil

    except Exception as e:
        print(f"⚠️ [FOTO ATENDIDO] Erro ao resolver foto via ModVinculoModulo para o agendamento {agendamento_id}: {e}")

    return jsonify({
        'sucesso': True,
        'agendamento_id': agendamento_id,
        'cliente_nome': nome_cliente,
        'url_foto_perfil': url_foto
    }), 200


def popular_configuracoes_agenda_legadas():
    """Garante que todas as empresas existentes possuam registro de configuração de agenda."""
    empresas_sem_config = db.session.query(EseEmpresa.id).outerjoin(
        AghConfiguracaoAgenda, EseEmpresa.id == AghConfiguracaoAgenda.empresa_id
    ).filter(AghConfiguracaoAgenda.id == None).all()

    novas_configs = []
    for (empresa_id,) in empresas_sem_config:
        novas_configs.append(AghConfiguracaoAgenda(
            empresa_id=empresa_id,
            antecedencia_minima_reagendamento_min=120,
            prazo_limite_reagendamento_dias=30,
            permitir_reagendamento_pos_horario=True,
            exigir_pagamento_antecipado=False,
            percentual_sinal_pagamento=0.00,
            taxa_agendamento=0.00,
            fidelidade_ativa=False,
            tolerancia_atraso_minutos=10
        ))

    if novas_configs:
        db.session.bulk_save_objects(novas_configs)
        db.session.commit()
        print(f"🚀 {len(novas_configs)} empresas legadas foram atualizadas com configurações de agenda padrão!")


@agenda_bp.route('/empresa/<string:empresa_id>/agendamentos/<string:agendamento_id>/liquidar', methods=['POST'])
@login_required
def liquidar_agendamento(empresa_id: str, agendamento_id: str):
    data = request.get_json(silent=True) or request.form or {}

    agendamento = AghAgendamento.query.filter_by(
        id=agendamento_id,
        empresa_id=empresa_id
    ).first_or_404()

    agora = datetime.now()

    try:
        # Encerramento gravando os IDs de 36 caracteres corretamente
        encerramento = AghAgendamentoEncerramento(
            agendamento_id=agendamento.id,
            empresa_id=empresa_id,
            usuario_id=str(current_user.id),
            data_hora_encerramento=agora,
            valor_total=data.get('valor_total', 0.0),
            forma_pagamento=data.get('forma_pagamento', 'dinheiro'),
            observacao=data.get('observacao', '')
        )
        db.session.add(encerramento)

        for item in agendamento.itens:
            if not item.data_hora_inicio_real:
                item.data_hora_inicio_real = item.data_hora_inicio or agora

            item.data_hora_fim_real = agora
            item.status_item = 'concluido'

        agendamento.status = 'finalizado'

        db.session.commit()

        return jsonify({
            'success': True,
            'message': 'Agendamento e itens liquidados com sucesso!'
        }), 200

    except Exception as e:
        db.session.rollback()
        print(f"[ERRO LIQUIDAR]: {str(e)}")
        return jsonify({'success': False, 'message': str(e)}), 500


@agenda_bp.route('/empresa/<int:empresa_id>/agendamentos/<int:agendamento_id>/itens/<int:item_id>/reabrir',
                 methods=['POST'])
@login_required
@requer_nivel(min_nivel=300)
def reabrir_item(empresa_id, agendamento_id, item_id):
    print("PAYLOAD RECEBIDO NA ROTA LIQUIDAR:", request.get_json(silent=True), request.form)
    agendamento = AghAgendamento.query.filter_by(id=agendamento_id, empresa_id=empresa_id).first_or_404()

    # Trava: Não reabre se o caixa já fechou a comanda
    if agendamento.status == 'concluido':
        return jsonify({'sucesso': False, 'mensagem': 'Comanda já liquidada. Solocite estorno ao administrador.'}), 400

    item = AghAgendamentoItem.query.filter_by(id=item_id, agendamento_id=agendamento_id).first_or_404()
    item.status_item = 'agendado'

    # Remove o registro de encerramento do item se existir
    AghAgendamentoEncerramento.query.filter_by(agendamento_item_id=item.id).delete()

    db.session.commit()
    return jsonify({'sucesso': True, 'mensagem': 'Item reaberto para atendimento.'})


@agenda_bp.route('/api/agendamento/<int:agendamento_id>/comanda-detalhes', methods=['GET'])
@login_required
def obter_detalhes_comanda(agendamento_id):
    """
    Retorna os dados consolidados da comanda (Cliente, Serviços e Produtos do PDV)
    recalculando e sincronizando a cobrança central (fin_cobrancas).
    """
    agendamento = AghAgendamento.query.get(agendamento_id)
    if not agendamento:
        return jsonify({'sucesso': False, 'mensagem': 'Agendamento não encontrado.'}), 404

    # --- 1. Resgate Robusto da Cobrança Central (fin_cobrancas) ---
    cobranca_id = getattr(agendamento, 'cobranca_id', None) or getattr(agendamento, 'id_cobranca', None)
    cobranca = Cobranca.query.get(cobranca_id) if cobranca_id else None

    # Fallback 1: Busca direta por origem AGENDAMENTO
    if not cobranca:
        cobranca = Cobranca.query.filter_by(origem_tipo='AGENDAMENTO', origem_id=agendamento.id).first()

    # Fallback 2: Busca por cliente_id/pessoa física ativa no local (cobre Auto-Compra)
    if not cobranca and getattr(agendamento, 'cliente_id', None):
        cliente_id_str = str(agendamento.cliente_id).strip()
        cobranca = Cobranca.query.filter(
            Cobranca.empresa_id == agendamento.empresa_id,
            Cobranca.cliente_id == cliente_id_str,
            Cobranca.status.in_(['PENDENTE', 'ABERTA', 'EM_ANDAMENTO'])
        ).order_by(Cobranca.data_emissao.desc()).first()

    if cobranca:
        cobranca_id = cobranca.id

    # --- 2. Busca e Processamento dos Serviços ---
    servicos_list = []
    itens_servico = getattr(agendamento, 'itens', []) or getattr(agendamento, 'servicos', []) or []

    for item in itens_servico:
        status_item = str(getattr(item, 'status_item', '') or getattr(item, 'status', '')).lower()
        if status_item not in ['cancelado', 'cancelada']:
            servico_obj = getattr(item, 'servico', None)
            nome_serv = getattr(item, 'nome_servico', None) or (servico_obj.nome if servico_obj else None) or 'Serviço'

            prof_obj = getattr(item, 'profissional', None)
            prof_nome = getattr(item, 'nome_profissional', None) or (
                prof_obj.nome if prof_obj else None) or 'Profissional'

            valor_serv = float(
                getattr(item, 'preco_unitario', 0)
                or getattr(item, 'valor_servico', 0)
                or getattr(item, 'valor', 0)
                or getattr(item, 'preco', 0)
                or (getattr(servico_obj, 'preco', 0) if servico_obj else 0)
                or 0
            )

            servicos_list.append({
                'item_id': item.id,
                'servico': nome_serv,
                'profissional': prof_nome,
                'valor': valor_serv
            })

    total_servicos = sum(s['valor'] for s in servicos_list)

    # --- 3. Busca e Agrupamento dos Produtos (Preservando Origem do Lançamento) ---
    produtos_grouped = defaultdict(lambda: {
        'produto_id': None,
        'nome': 'Produto',
        'quantidade': 0,
        'preco_unitario': 0.0,
        'valor_total': 0.0,
        'origem': 'COLABORADOR'
    })

    if cobranca_id:
        itens_pdv = PdvComandaItem.query.filter_by(cobranca_id=cobranca_id).all()

        for item_pdv in itens_pdv:
            pid = item_pdv.produto_id
            qtd = int(item_pdv.quantidade or 1)
            p_unit = float(item_pdv.preco_unitario or 0.0)
            v_total = float(item_pdv.valor_total or (qtd * p_unit))

            # Resgate explícito da origem (AUTO_COMPRA vs COLABORADOR)
            origem = str(getattr(item_pdv, 'origem_lancamento', '') or getattr(item_pdv, 'origem_item',
                                                                               '') or 'COLABORADOR').upper()

            # Chave agrupa por produto E origem para separar auto-compra do colaborador
            group_key = f"{pid}_{origem}" if pid else f"item_{item_pdv.id}_{origem}"

            nome_prod = (
                    getattr(item_pdv, 'nome_produto', None)
                    or (item_pdv.produto.nome if getattr(item_pdv, 'produto', None) else None)
                    or f"Produto #{pid}"
            )

            produtos_grouped[group_key]['produto_id'] = pid
            produtos_grouped[group_key]['nome'] = nome_prod
            produtos_grouped[group_key]['quantidade'] += qtd
            produtos_grouped[group_key]['preco_unitario'] = p_unit
            produtos_grouped[group_key]['valor_total'] += v_total
            produtos_grouped[group_key]['origem'] = origem

    produtos_list = list(produtos_grouped.values())
    total_produtos = sum(p['valor_total'] for p in produtos_list)

    # --- 4. Cálculo e Atualização em Tempo Real de fin_cobrancas ---
    total_bruto = total_servicos + total_produtos

    if cobranca:
        cobranca.valor_bruto = total_bruto

        desconto = float(cobranca.valor_desconto or 0.0)
        acrescimo = float(cobranca.valor_acrescimo or 0.0)
        cobranca.valor_liquido = total_bruto - desconto + acrescimo

        # Garante vínculo do cliente_id se estava nulo
        if not cobranca.cliente_id and getattr(agendamento, 'cliente_id', None):
            cobranca.cliente_id = str(agendamento.cliente_id).strip()

        db.session.commit()

    # --- 5. Dados do Cliente ---
    cliente_nome = "Cliente Presencial"
    cliente_obj = getattr(agendamento, 'cliente', None)
    if cliente_obj:
        cliente_nome = getattr(cliente_obj, 'nome', None) or getattr(cliente_obj, 'nome_completo', None) or cliente_nome
    elif getattr(agendamento, 'nome_cliente', None):
        cliente_nome = agendamento.nome_cliente

    cliente_id = getattr(agendamento, 'cliente_id', None) or getattr(agendamento, 'id_cliente', None)

    return jsonify({
        'sucesso': True,
        'agendamento_id': agendamento.id,
        'cobranca_id': cobranca_id,
        'cliente': {
            'id': cliente_id,
            'nome': cliente_nome
        },
        'servicos': servicos_list,
        'produtos': produtos_list,
        'totais': {
            'servicos': total_servicos,
            'produtos': total_produtos,
            'geral': total_bruto,
            'valor_desconto': float(cobranca.valor_desconto) if cobranca else 0.0,
            'valor_acrescimo': float(cobranca.valor_acrescimo) if cobranca else 0.0,
            'valor_liquido': float(cobranca.valor_liquido) if cobranca else total_bruto
        }
    }), 200


@agenda_bp.route('/api/agendamento/reabrir-atendimento', methods=['POST'])
@login_required
def reabrir_atendimento_admin():
    # VERIFICAÇÃO DE PERMISSÃO / AUDITORIA DE ADMINISTRADOR
    eh_admin = False
    if hasattr(current_user, 'perfil'):
        eh_admin = str(current_user.perfil).lower() in ['admin', 'administrador', 'gerente']
    elif hasattr(current_user, 'is_admin'):
        eh_admin = current_user.is_admin

    if not eh_admin:
        return jsonify({
            'sucesso': False,
            'mensagem': 'Acesso negado: Apenas administradores podem reabrir atendimentos finalizados.'
        }), 403

    data = request.get_json(force=True, silent=True) or {}
    agendamento_id = data.get('agendamento_id')
    item_id = data.get('item_id')

    if not agendamento_id:
        return jsonify({'sucesso': False, 'mensagem': 'ID do agendamento é obrigatório.'}), 400

    agendamento = AghAgendamento.query.get_or_404(agendamento_id)

    # Trava: Não permite reabrir se a cobrança financeira já tiver sido paga e quitada
    cobranca = Cobranca.query.filter_by(origem_tipo='AGENDAMENTO', origem_id=agendamento.id).first()
    if cobranca and cobranca.status == 'PAGO':
        return jsonify({
            'sucesso': False,
            'mensagem': 'Não é possível reabrir um atendimento cuja comanda já foi PAGA e quitada.'
        }), 400

    # Restaura status do agendamento para 'em_andamento'
    agendamento.status = 'em_andamento'

    # Preserva o histórico do item, apenas retornando seu status operacional
    for item in agendamento.itens:
        if not item_id or item.id == item_id:
            item.status_item = 'em_andamento'

    db.session.commit()

    return jsonify({
        'sucesso': True,
        'mensagem': f'Atendimento #{agendamento.id} reaberto pelo Administrador com sucesso.'
    }), 200


import uuid
from datetime import datetime


@agenda_bp.route('/api/agendamento/encerrar-clique', methods=['POST'])
@login_required
def encerrar_clique():
    """
    Liquidação Financeira e Fechamento Definitivo da Comanda.
    Aplica o status 'concluido' estritamente após o clique em 'Liquidar Comanda'
    nas tabelas: AghAgendamento, AghAgendamentoItem e AghAgendamentoEncerramento.
    """
    data = request.get_json(force=True, silent=True) or {}
    agendamento_id = data.get('agendamento_id')
    empresa_id = session.get('empresa_id') or data.get('empresa_id') or 2

    if not agendamento_id:
        return jsonify({'sucesso': False, 'mensagem': 'Parâmetro agendamento_id é obrigatório.'}), 400

    agendamento = AghAgendamento.query.get(agendamento_id)
    if not agendamento:
        return jsonify({'sucesso': False, 'mensagem': 'Agendamento não encontrado.'}), 404

    agora = obter_hora_local() if callable(globals().get('obter_hora_local')) else datetime.now()

    try:
        # =========================================================================
        # 1. ATUALIZAÇÃO DOS ITENS (AghAgendamentoItem) -> 'concluido'
        # =========================================================================
        itens_discriminados = []
        for item in agendamento.itens:
            status_item_atual = str(getattr(item, 'status_item', '')).lower()
            if status_item_atual != 'cancelado':
                if not getattr(item, 'data_hora_inicio_real', None):
                    item.data_hora_inicio_real = getattr(item, 'data_hora_inicio', None) or agora
                if not getattr(item, 'data_hora_fim_real', None):
                    item.data_hora_fim_real = agora

                item.status_item = 'concluido'

                nome_item = getattr(item, 'nome_servico', None) or getattr(item, 'descricao', 'Serviço/Item')
                preco_item = float(getattr(item, 'preco_unitario', 0.0) or getattr(item, 'valor', 0.0))
                itens_discriminados.append(f"• {nome_item}: R$ {preco_item:.2f}")

        # =========================================================================
        # 2. ATUALIZAÇÃO DO AGENDAMENTO PAI (AghAgendamento) -> 'concluido'
        # =========================================================================
        agendamento.status = 'concluido'

        if hasattr(agendamento, 'data_hora_fim_real'):
            agendamento.data_hora_fim_real = agora
        elif hasattr(agendamento, 'data_hora_fim'):
            agendamento.data_hora_fim = agora

        if hasattr(agendamento, 'pago'):
            agendamento.pago = True
        if hasattr(agendamento, 'concluido'):
            agendamento.concluido = True

        # =========================================================================
        # 3. PROCESSAMENTO FINANCEIRO DA COMANDA (AghAgendamentoEncerramento)
        # =========================================================================
        forma_pagto = data.get('forma_pagamento', 'PIX')
        valor_final = data.get('valor_final') if data.get('valor_final') is not None else float(
            agendamento.recalcular_total() if hasattr(agendamento, 'recalcular_total') else getattr(agendamento, 'valor_total', 0.0)
        )
        obs = data.get('observacao') or data.get('observacoes', '')
        avaliacao = data.get('avaliacao') or data.get('nota_avaliacao_cliente') or None

        encerramentos = AghAgendamentoEncerramento.query.filter_by(agendamento_id=agendamento.id).all()

        if encerramentos:
            qtd = len(encerramentos)
            for enc in encerramentos:
                enc.forma_pagamento = forma_pagto
                enc.valor_final_cobrado = valor_final / qtd if qtd > 0 else valor_final
                enc.data_hora_encerramento = agora
                if hasattr(enc, 'status'):
                    enc.status = 'concluido'
                if obs:
                    if hasattr(enc, 'observacao'): enc.observacao = obs
                    if hasattr(enc, 'observacoes'): enc.observacoes = obs
                if avaliacao:
                    enc.nota_avaliacao_cliente = int(avaliacao)
        else:
            if agendamento.itens:
                itens_validos = [i for i in agendamento.itens if str(getattr(i, 'status_item', '')).lower() != 'cancelado']
                qtd_itens = len(itens_validos) or len(agendamento.itens)
                valor_por_item = valor_final / qtd_itens if qtd_itens > 0 else valor_final

                for item in agendamento.itens:
                    if str(getattr(item, 'status_item', '')).lower() == 'cancelado':
                        continue

                    colab_id = getattr(item, 'colaborador_id_contrato', None) or getattr(item, 'profissional_id', None)

                    novo_enc = AghAgendamentoEncerramento(
                        agendamento_id=int(agendamento.id),
                        agendamento_item_id=item.id,
                        empresa_id=int(empresa_id),
                        colaborador_contrato_id=str(colab_id) if colab_id else None,
                        usuario_id=str(agendamento.cliente_id) if agendamento.cliente_id else None,
                        forma_pagamento=forma_pagto,
                        valor_total=getattr(item, 'valor', 0) or (
                            agendamento.valor_total / qtd_itens if getattr(agendamento, 'valor_total', None) else 0),
                        valor_final_cobrado=valor_por_item,
                        observacao=obs if hasattr(AghAgendamentoEncerramento, 'observacao') else None,
                        observacoes=obs if hasattr(AghAgendamentoEncerramento, 'observacoes') else None,
                        nota_avaliacao_cliente=int(avaliacao) if avaliacao else None,
                        data_hora_inicio_real=getattr(item, 'data_hora_inicio_real', None) or agendamento.data_hora_inicio,
                        data_hora_fim_real=getattr(item, 'data_hora_fim_real', None) or agora,
                        data_hora_encerramento=agora
                    )
                    if hasattr(novo_enc, 'status'):
                        novo_enc.status = 'concluido'

                    db.session.add(novo_enc)
            else:
                novo_enc = AghAgendamentoEncerramento(
                    agendamento_id=int(agendamento.id),
                    empresa_id=int(empresa_id),
                    usuario_id=str(agendamento.cliente_id) if agendamento.cliente_id else None,
                    forma_pagamento=forma_pagto,
                    valor_total=getattr(agendamento, 'valor_total', 0.0),
                    valor_final_cobrado=valor_final,
                    data_hora_encerramento=agora
                )
                if hasattr(novo_enc, 'status'):
                    novo_enc.status = 'concluido'

                db.session.add(novo_enc)

        # =========================================================================
        # 4. ATUALIZAÇÃO DA COBRANÇA E LANÇAMENTO FINANCEIRO (COM DADOS FISCAIS)
        # =========================================================================
        try:
            # Recupera o objeto cliente/usuário associado ao agendamento para extração de dados fiscais
            cliente_obj = getattr(agendamento, 'cliente', None) or getattr(agendamento, 'usuario', None)

            # Extração segura dos dados do cliente
            cli_id_val = str(agendamento.cliente_id).strip() if getattr(agendamento, 'cliente_id', None) else (
                str(getattr(cliente_obj, 'id', '')).strip() if cliente_obj else None)
            cli_cpf_hash = getattr(cliente_obj, 'cpf_hash', None) if cliente_obj else None
            cli_cpf_cnpj = getattr(cliente_obj, 'cpf_cnpj', None) or getattr(cliente_obj, 'cpf',
                                                                             None) or getattr(cliente_obj,
                                                                                              'cnpj',
                                                                                              None) if cliente_obj else None

            # 1. Busca estrita e direta da cobrança pelo ID de origem do agendamento
            cobranca = Cobranca.query.filter_by(
                origem_tipo='AGENDAMENTO',
                origem_id=agendamento.id
            ).first()

            # Se a comanda não existir, cria-se a cobrança oficial preenchendo todos os dados fiscais e de cliente
            if not cobranca:
                cobranca = Cobranca(
                    uuid_cobranca=str(uuid.uuid4()),
                    codigo_transacao=f"COB-{agora.strftime('%Y%m%d')}-{agendamento.id}",
                    empresa_id=int(agendamento.empresa_id),
                    cliente_id=cli_id_val if cli_id_val else None,
                    origem_tipo='AGENDAMENTO',
                    origem_id=agendamento.id,
                    valor_bruto=valor_final,
                    valor_liquido=valor_final,
                    status='PENDENTE',
                    data_emissao=agora,
                    data_vencimento=agora
                )
                db.session.add(cobranca)
                db.session.flush()  # Garante o ID para as amarrações seguintes

            # 2. Atualiza e garante o preenchimento dos dados do cliente e fiscais na cobrança existente ou nova
            if cli_id_val and not cobranca.cliente_id:
                cobranca.cliente_id = cli_id_val
            if cli_cpf_hash and not cobranca.cpf_hash:
                cobranca.cpf_hash = cli_cpf_hash
            if cli_cpf_cnpj and not cobranca.cpf_cnpj_fiscal:
                cobranca.cpf_cnpj_fiscal = cli_cpf_cnpj

            # 3. Liquidação imediata e definitiva da comanda
            cobranca.status = 'PAGO'
            cobranca.valor_liquido = valor_final
            cobranca.valor_pago = valor_final
            cobranca.data_quitacao = agora

            if hasattr(cobranca, 'usuario_fechamento_id') and current_user and current_user.is_authenticated:
                cobranca.usuario_fechamento_id = current_user.id

            cobranca_id_vinculo = cobranca.id

            # 4. Busca ou criação do Lançamento Financeiro correspondente
            lancamento = LancamentoFinanceiro.query.filter_by(
                agendamento_id=agendamento.id,
                origem_tipo='AGENDAMENTO'
            ).first()

            desc_lancamento = f"Receita de agendamento #{agendamento.id}"
            if obs:
                desc_lancamento += f" - Obs: {obs}"

            if not lancamento:
                lancamento = LancamentoFinanceiro(
                    uuid_lancamento=str(uuid.uuid4()),
                    empresa_id=int(agendamento.empresa_id),
                    cobranca_id=cobranca_id_vinculo,
                    origem_tipo='AGENDAMENTO',
                    agendamento_id=agendamento.id,
                    tipo_operacao='RECEITA',
                    descricao=desc_lancamento,
                    valor=valor_final,
                    forma_pagamento=forma_pagto,
                    status='LIQUIDADO',
                    data_pagamento=agora,
                    data_vencimento=agora,
                    criado_em=agora
                )
                db.session.add(lancamento)
            else:
                lancamento.cobranca_id = cobranca_id_vinculo
                lancamento.valor = valor_final
                lancamento.forma_pagamento = forma_pagto
                lancamento.status = 'LIQUIDADO'
                lancamento.data_pagamento = agora
                lancamento.descricao = desc_lancamento
                if hasattr(lancamento, 'atualizado_em'):
                    lancamento.atualizado_em = agora

            db.session.commit()

        except Exception as e:
            db.session.rollback()
            raise e

            # =========================================================================
            # 5. NOTIFICAÇÕES E DISPATCHER
            # =========================================================================
            if agendamento.cliente_id:
                try:
                    from feedin.modules.agenda.services.notificacao_service import AghNotificacaoService
                except Exception as err_imp:
                    logger.error(f"⚠️ Falha ao importar AghNotificacaoService: {str(err_imp)}")
                    AghNotificacaoService = None

                if AghNotificacaoService is not None:
                    # A) NOTIFICAÇÃO 1: Comprovante de Pagamento
                    try:
                        link_comprovante = url_for(
                            'agenda.visualizar_comprovante',
                            agendamento_id=agendamento.id,
                            _external=True
                        )

                        lista_itens_str = "\n".join(
                            itens_discriminados) if itens_discriminados else "• Atendimento Geral"

                        msg_comprovante = (
                            f"Recebemos o pagamento de R$ {valor_final:.2f} ({forma_pagto}).\n\n"
                            f"📋 **Serviços/Itens Discriminados:**\n"
                            f"{lista_itens_str}"
                        )

                        AghNotificacaoService.criar_notificacao(
                            empresa_id=int(empresa_id),
                            destinatario_id=agendamento.cliente_id,
                            papel_destinatario='cliente',
                            agendamento_id=agendamento.id,
                            titulo="🧾 Comprovante de Pagamento Disponível",
                            mensagem=msg_comprovante,
                            tipo_evento="liquidacao_comprovante",
                            nivel="info",
                            payload_extra={'link_comprovante': link_comprovante, 'valor_pago': float(valor_final)}
                        )
                    except Exception as err_notif:
                        logger.error(f"⚠️ Erro ao disparar notificação in-app do comprovante: {str(err_notif)}")

                    # B) NOTIFICAÇÃO 2: Solicitação de Avaliação (Gatilho para o Modal Estilo Uber)
                    try:
                        msg_avaliacao = "Sua opinião é muito importante para nós! Como foi sua experiência nesse atendimento?"
                        link_avaliacao = url_for('agenda.dashboard_cliente', _external=True)

                        AghNotificacaoService.criar_notificacao(
                            empresa_id=int(empresa_id),
                            destinatario_id=agendamento.cliente_id,
                            papel_destinatario='cliente',
                            agendamento_id=agendamento.id,
                            titulo="⭐ Avalie seu Atendimento",
                            mensagem=msg_avaliacao,
                            tipo_evento="solicitacao_avaliacao",
                            nivel="info",
                            payload_extra={
                                'agendamento_id': agendamento.id,
                                'link_avaliacao': link_avaliacao
                            }
                        )
                        logger.info(
                            f"⭐ Notificação de avaliação registrada com sucesso para o Agendamento #{agendamento.id}")

                    except Exception as err_rating_notif:
                        logger.error(f"⚠️ Erro ao disparar notificação in-app de avaliação: {str(err_rating_notif)}")

        # Dispatcher do WhatsApp para Comprovante
        try:
            from feedin.modules.agenda.services.dispatchers import dispatch_comprovante_whatsapp
            dispatch_comprovante_whatsapp(agendamento.id)
        except Exception as err_disp:
            logger.error(f"⚠️ Erro ao acionar o dispatcher de WhatsApp: {str(err_disp)}")

        return jsonify({
            'sucesso': True,
            'success': True,
            'mensagem': 'Comanda encerrada, quitada e comprovante gerado com sucesso!',
            'agendamento_id': agendamento.id,
            'novo_status': 'concluido'
        }), 200

    except Exception as e:
        db.session.rollback()
        return jsonify({
            'sucesso': False,
            'mensagem': f'Erro ao finalizar comanda: {str(e)}'
        }), 500


def item_to_dict(item):
    dt_inicio = item.data_hora_inicio_real or item.data_hora_inicio
    inicio_real_str = dt_inicio.strftime('%H:%M') if dt_inicio else None

    return {
        'id': item.id,
        'agendamento_id': item.agendamento_id,
        'servico_id': item.servico_id,
        'data_hora_inicio_real': inicio_real_str,
        'inicio_real': inicio_real_str,
        'status_item': item.status_item
    }


def normalizar_payload_colaborador(colab):
    """Garante uma estrutura de dicionário uniforme para renderização em qualquer template Jinja2."""
    if not colab:
        return {
            'id': '',
            'nome': 'Profissional',
            'foto_url': None,
            'cargo': 'Especialista'
        }

    # Resolve Nome
    nome = getattr(colab, 'nome', None) or getattr(getattr(colab, 'usuario', None), 'nome', 'Profissional')

    # Resolve Foto de Perfil
    foto_url = (
            getattr(colab, 'url_foto_profissional', None) or
            getattr(colab, 'foto_url', None) or
            getattr(getattr(colab, 'usuario', None), 'url_foto_perfil', None)
    )

    # Resolve Cargo/Especialidade
    cargo = getattr(colab, 'nome_cargo_formatado', None) or getattr(getattr(colab, 'cargo', None), 'nome',
                                                                    'Especialista')

    return {
        'id': str(getattr(colab, 'uuid_colaborador', None) or getattr(colab, 'id', '')),
        'nome': nome,
        'foto_url': foto_url,
        'cargo': cargo
    }


@agenda_bp.route('/agendamento/encerrar-clique', methods=['POST'])
def encerrar_agendamento_clique():
    data = request.get_json(silent=True)

    if not data:
        return jsonify({
            'sucesso': False,
            'mensagem': 'Payload JSON inválido ou Ausente.'
        }), 400

    # 1. Extração e sanitização dos dados
    agendamento_id = data.get('agendamento_id')
    cobranca_id = data.get('cobranca_id')
    forma_pagamento = data.get('forma_pagamento', 'PIX')
    observacao = str(data.get('observacao', '')).strip()
    avaliacao_raw = data.get('avaliacao', 5)

    # Parâmetros de ajuste financeiro enviados no encerramento
    desconto_raw = data.get('valor_desconto', 0.0)
    acrescimo_raw = data.get('valor_acrescimo', 0.0)
    valor_pago_raw = data.get('valor_pago')

    if not agendamento_id:
        return jsonify({
            'sucesso': False,
            'mensagem': 'ID do agendamento é obrigatório.'
        }), 400

    # Sanitização numérica
    try:
        desconto = float(desconto_raw) if desconto_raw else 0.0
        acrescimo = float(acrescimo_raw) if acrescimo_raw else 0.0
        valor_pago_informado = float(valor_pago_raw) if valor_pago_raw is not None else None
    except (ValueError, TypeError):
        desconto = 0.0
        acrescimo = 0.0
        valor_pago_informado = None

    try:
        avaliacao = int(avaliacao_raw) if avaliacao_raw is not None else 5
    except (ValueError, TypeError):
        avaliacao = 5

    # 2. Busca e validações de regra de negócio
    agendamento = AghAgendamento.query.get(agendamento_id)

    if not agendamento:
        return jsonify({
            'sucesso': False,
            'mensagem': 'Agendamento não encontrado.'
        }), 404

    if agendamento.status == 'finalizado':
        return jsonify({
            'sucesso': False,
            'mensagem': 'Esta comanda/agendamento já foi finalizada anteriormente.'
        }), 400

    if agendamento.status == 'cancelado':
        return jsonify({
            'sucesso': False,
            'mensagem': 'Não é possível encerrar um agendamento cancelado.'
        }), 400

    agora = datetime.now()
    empresa_id = getattr(agendamento, 'empresa_id', 1)
    cliente_id = getattr(agendamento, 'cliente_id', None)

    # 3. Bloco Transacional Híbrido (Consolidação via pdv_comanda_itens)
    try:
        # A. Localiza ou gera a Cobrança Principal (fin_cobrancas)
        cobranca = None
        if cobranca_id:
            cobranca = Cobranca.query.get(cobranca_id)

        if not cobranca:
            cobranca = Cobranca.query.filter_by(
                origem_tipo='AGENDAMENTO',
                origem_id=agendamento.id
            ).first()

        if not cobranca:
            codigo_trans = f"COB-{agora.strftime('%Y%m%d')}-{agendamento.id}"
            cobranca = Cobranca(
                codigo_transacao=codigo_trans,
                empresa_id=empresa_id,
                cliente_id=cliente_id,
                origem_tipo='AGENDAMENTO',
                origem_id=agendamento.id,
                valor_bruto=0.0,
                valor_liquido=0.0,
                status='PENDENTE',
                data_emissao=agora
            )
            db.session.add(cobranca)
            db.session.flush()  # Garante geração do ID caso tenha sido criada agora

        # B. Busca o valor base do serviço do agendamento
        valor_servico_base = float(
            getattr(agendamento, 'valor_total', 0.0) or getattr(agendamento, 'valor', 0.0) or 0.0
        )

        # C. Busca todos os produtos/itens gravados na tabela pdv_comanda_itens para esta cobrança
        itens_pdv = PdvComandaItem.query.filter_by(cobranca_id=cobranca.id).all()
        total_produtos_pdv = sum(float(item.valor_total or 0.0) for item in itens_pdv)

        # D. Consolida o Valor Bruto e Valor Líquido na fin_cobrancas
        valor_bruto = valor_servico_base + total_produtos_pdv
        valor_liquido = max(0.0, valor_bruto + acrescimo - desconto)

        cobranca.valor_bruto = valor_bruto
        cobranca.valor_desconto = desconto
        cobranca.valor_acrescimo = acrescimo
        cobranca.valor_liquido = valor_liquido

        # Define valor pago real (se não informado, assume a quitação integral do valor líquido)
        valor_efetivo_pago = valor_pago_informado if valor_pago_informado is not None else valor_liquido

        # E. Registra o Pagamento da Cobrança (fin_cobranca_pagamentos)
        pagamento = CobrancaPagamento(
            cobranca_id=cobranca.id,
            forma_pagamento=forma_pagamento,
            valor_pago=valor_efetivo_pago,
            operacao_tipo='MANUAL',
            observacao=observacao,
            status='CONFIRMADO',
            data_pagamento=agora
        )
        db.session.add(pagamento)

        # Atualiza status e saldos da cobrança
        cobranca.recalcular_saldos()

        # F. Registra o Lançamento Financeiro de Receita (fin_lancamentos_financeiros)
        novo_lancamento = LancamentoFinanceiro(
            empresa_id=empresa_id,
            cobranca_id=cobranca.id,
            agendamento_id=agendamento.id,
            cliente_id=cliente_id,
            origem_tipo='AGENDAMENTO',
            tipo_operacao='RECEITA',
            descricao=f"Encerramento Comanda #{agendamento.id}",
            valor=valor_efetivo_pago,
            forma_pagamento=forma_pagamento,
            observacao=observacao,
            status='LIQUIDADO',
            status_pagamento='PAGO',
            data_pagamento=agora,
            data_vencimento=agora,
            criado_em=agora
        )
        db.session.add(novo_lancamento)

        # G. Atualiza os marcadores do Agendamento
        agendamento.status = 'finalizado'

        if not getattr(agendamento, 'fim_real', None):
            agendamento.fim_real = agora

        if hasattr(agendamento, 'data_encerramento'):
            agendamento.data_encerramento = agora

        if hasattr(agendamento, 'avaliacao'):
            agendamento.avaliacao = avaliacao

        db.session.commit()

        return jsonify({
            'sucesso': True,
            'mensagem': 'Comanda unificada encerrada com sucesso.',
            'agendamento_id': agendamento.id,
            'cobranca_id': cobranca.id,
            'valor_bruto': valor_bruto,
            'valor_liquido': valor_liquido,
            'status': agendamento.status
        }), 200

    except Exception as e:
        db.session.rollback()
        print(f"[ERRO CRÍTICO] Falha ao encerrar agendamento #{agendamento_id}: {str(e)}")
        return jsonify({
            'sucesso': False,
            'mensagem': f'Erro interno ao processar o encerramento: {str(e)}'
        }), 500


from feedin.modules.billing.models import LancamentoFinanceiro, Cobranca

@agenda_bp.route('/comprovante/<int:agendamento_id>', methods=['GET'])
def visualizar_comprovante(agendamento_id):
    """
    Renderiza o comprovante financeiro de pagamento e resumo de execução.
    Acessível EXCLUSIVAMENTE para agendamentos com status 'concluido' (quitados/liquidados).
    """
    # 1. Busca o agendamento real via ORM
    agendamento = AghAgendamento.query.get_or_404(agendamento_id)

    # 2. Validação Estrita: Somente o status 'concluido' (pós-pagamento) permite emissão do comprovante
    if str(agendamento.status).lower() != 'concluido':
        return render_template(
            'erro_comprovante.html',
            mensagem="Comprovante indisponível. O agendamento só possui comprovante financeiro após a liquidação/pagamento ('concluido')."
        ), 400

    # 3. Busca o lançamento financeiro associado
    lancamento = LancamentoFinanceiro.query.filter_by(
        agendamento_id=agendamento.id,
        status='LIQUIDADO'
    ).order_by(LancamentoFinanceiro.id.desc()).first()

    # Fallback: Recupera via comanda universal (fin_cobrancas)
    cobranca = Cobranca.query.filter_by(
        origem_tipo='AGENDAMENTO',
        origem_id=agendamento.id
    ).first()

    pagamento_confirmado = (
        [p for p in cobranca.pagamentos if p.status == 'CONFIRMADO'][-1]
        if cobranca and cobranca.pagamentos else None
    )

    # 4. Resolução de Titular / Pagador
    nome_pagador = 'Não informado'
    cpf_pagador = 'Não informado'

    if lancamento and getattr(lancamento, 'cliente', None):
        nome_pagador = getattr(lancamento.cliente, 'nome', 'Cliente Avulso')
        cpf_pagador = getattr(lancamento.cliente, 'cpf', None) or getattr(lancamento.cliente, 'cpf_cnpj', 'Não informado')
    elif cobranca and getattr(cobranca, 'cliente', None):
        nome_pagador = getattr(cobranca.cliente, 'nome', 'Cliente Avulso')
        cpf_pagador = getattr(cobranca.cliente, 'cpf', None) or getattr(cobranca.cliente, 'cpf_cnpj', 'Não informado')
    elif agendamento.cliente:
        nome_pagador = getattr(agendamento.cliente, 'nome', 'Cliente Avulso')
        cpf_pagador = getattr(agendamento.cliente, 'cpf', None) or getattr(agendamento.cliente, 'cpf_cnpj', 'Não informado')

    # 5. Beneficiário Condicional (Só exibe se for estritamente diferente do pagador)
    nome_beneficiario = None
    if agendamento.beneficiario:
        nome_beneficiario = getattr(agendamento.beneficiario, 'nome', None)

    # Se o nome do beneficiário for idêntico ao pagador, tratamos como None para ocultar a linha extra
    if nome_beneficiario and nome_beneficiario.strip().lower() == nome_pagador.strip().lower():
        nome_beneficiario = None

    # 6. Resolução dos Profissionais (Baseada em AghAgendamentoItem / ColaboradorContrato)
    profissionais_set = set()
    if getattr(agendamento, 'prestador', None) and getattr(agendamento.prestador, 'nome', None):
        profissionais_set.add(agendamento.prestador.nome)

    for item in agendamento.itens:
        if str(getattr(item, 'status_item', '')).lower() != 'cancelado':
            # Usa a property robusta nome_profissional do modelo AghAgendamentoItem
            nome_prof_item = getattr(item, 'nome_profissional', None)
            if nome_prof_item and nome_prof_item != "Profissional":
                profissionais_set.add(nome_prof_item)

    lista_profissionais = list(profissionais_set) if profissionais_set else ['Atendimento Geral']

    # 7. Resolução dos dados da Empresa
    empresa_nome = agendamento.empresa.razao_social if agendamento.empresa else "Estabelecimento"
    empresa_cnpj = getattr(agendamento.empresa, 'cnpj', "00.000.000/0001-00")

    # 8. Mapeamento dos itens do agendamento
    servicos_prestados = []
    for item in agendamento.itens:
        if str(getattr(item, 'status_item', '')).lower() != 'cancelado':
            servicos_prestados.append({
                'nome': getattr(item, 'nome_servico', None) or getattr(item, 'descricao', 'Serviço Prestado'),
                'valor': float(item.preco_unitario or item.valor or 0.00)
            })

    # 9. Definição da data e valor pago
    if lancamento:
        data_emissao = lancamento.data_pagamento.strftime('%d/%m/%Y %H:%M') if lancamento.data_pagamento else agendamento.criado_em.strftime('%d/%m/%Y %H:%M')
        forma_pagto = lancamento.forma_pagamento or 'PIX'
        valor_pago = float(lancamento.valor)
    elif pagamento_confirmado:
        data_emissao = pagamento_confirmado.data_pagamento.strftime('%d/%m/%Y %H:%M') if pagamento_confirmado.data_pagamento else agendamento.criado_em.strftime('%d/%m/%Y %H:%M')
        forma_pagto = pagamento_confirmado.forma_pagamento or 'PIX'
        valor_pago = float(pagamento_confirmado.valor_pago)
    else:
        data_emissao = agendamento.criado_em.strftime('%d/%m/%Y %H:%M')
        forma_pagto = 'PIX'
        valor_pago = float(agendamento.valor_total or 0.00)

    # 10. Payload final
    dados_comprovante = {
        'comprovante_num': f"REC-{agendamento.id:06d}",
        'data_emissao': data_emissao,
        'pagador_nome': nome_pagador,
        'pagador_cpf': cpf_pagador,
        'beneficiario_nome': nome_beneficiario, # Virá None se for o mesmo que o pagador
        'profissionais': lista_profissionais,
        'servicos': servicos_prestados,
        'forma_pagamento': forma_pagto,
        'valor_total': valor_pago,
        'empresa_nome': empresa_nome,
        'empresa_cnpj': empresa_cnpj
    }

    return render_template('agenda/comprovante_template.html', c=dados_comprovante)


# Arquivo: app/estoque/routes.py (ou similar)

@agenda_bp.route('/estoque/api/produto/buscar-barras/<path:termo>', methods=['GET'])
@agenda_bp.route('/estoque/api/produto/buscar-barras', methods=['GET'])
def buscar_produto_barras(termo=None):
    termo_busca = (termo or request.args.get('q') or request.args.get('termo') or '').strip()

    if not termo_busca or len(termo_busca) < 2:
        return jsonify([]), 200

    produtos = ProdutoCatalogo.query.filter(
        (ProdutoCatalogo.codigo_barras.ilike(f'%{termo_busca}%')) |
        (ProdutoCatalogo.nome.ilike(f'%{termo_busca}%'))
    ).limit(10).all()

    resultado = []
    for prod in produtos:
        preco_val = float(getattr(prod, 'preco_venda', 0.0) or getattr(prod, 'valor', 0.0) or getattr(prod, 'preco', 0.0) or 0.0)
        resultado.append({
            'id': prod.id,
            'produto_id': prod.id,
            'codigo': getattr(prod, 'codigo_barras', None) or f"PROD-{prod.id}",
            'codigo_barras': getattr(prod, 'codigo_barras', None) or f"PROD-{prod.id}",
            'nome': prod.nome,
            'descricao': prod.nome,
            'preco': preco_val,
            'valor_unitario': preco_val,
            'preco_venda': float(getattr(prod, 'preco_venda', 0) or getattr(prod, 'preco', 0)),
            'estoque_atual': float(
                getattr(prod, 'estoque_atual', 0) or getattr(prod, 'quantidade_saldo', 0) or getattr(prod, 'quantidade',
                                                                                                     0))
        })

    return jsonify(resultado), 200


@agenda_bp.route('/api/cliente/auto-compra', methods=['POST'])
@login_required
def processar_auto_compra():
    data = request.get_json(force=True, silent=True) or {}

    # 1. Extração dos dados do payload
    itens_envio = data.get('itens', [])
    if itens_envio and isinstance(itens_envio, list):
        primeiro_item = itens_envio[0]
        produto_id = primeiro_item.get('produto_id') or primeiro_item.get('id_produto')
        quantidade = int(primeiro_item.get('quantidade', 1))
    else:
        produto_id = data.get('produto_id') or data.get('id_produto')
        quantidade = int(data.get('quantidade', 1))

    empresa_id = data.get('empresa_id') or session.get('empresa_id') or 2

    if not produto_id:
        return jsonify({'success': False, 'message': 'Nenhum produto selecionado.'}), 400

    cliente_uuid_str = str(current_user.id).strip()

    try:
        # 2. Busca ou criação da Cobrança em aberto
        cobranca = Cobranca.query.filter(
            Cobranca.empresa_id == empresa_id,
            Cobranca.cliente_id == cliente_uuid_str,
            Cobranca.status.in_(['PENDENTE', 'ABERTA', 'EM_ANDAMENTO'])
        ).order_by(Cobranca.id.desc()).first()

        if not cobranca:
            agendamento = AghAgendamento.query.filter(
                AghAgendamento.cliente_id == cliente_uuid_str,
                AghAgendamento.empresa_id == empresa_id,
                AghAgendamento.status.in_(
                    ['agendado', 'confirmado', 'aguardando', 'em_atendimento', 'em_andamento', 'soft_lock'])
            ).order_by(AghAgendamento.data_hora_inicio.desc()).first()

            codigo_tx = f"AUTO-{empresa_id}-{cliente_uuid_str[:8]}-{int(datetime.now().timestamp())}"
            cobranca = Cobranca(
                empresa_id=empresa_id,
                cliente_id=cliente_uuid_str,
                origem_tipo='AGENDAMENTO' if agendamento else 'AUTO_COMPRA',
                origem_id=agendamento.id if agendamento else None,
                codigo_transacao=codigo_tx,
                status='PENDENTE',
                valor_bruto=0.0,
                valor_liquido=0.0
            )
            db.session.add(cobranca)
            db.session.flush()

        # 3. Resgate seguro do produto
        prod_obj = None
        try:
            # from app.models import ProdutoCatalogo
            prod_obj = ProdutoCatalogo.query.get(int(produto_id))
        except Exception:
            pass

        v_unit = float(
            getattr(prod_obj, 'preco_venda', 0.0) or getattr(prod_obj, 'preco', 0.0) or 0.0) if prod_obj else 0.0

        # 4. Gravação limpa do PdvComandaItem
        novo_item = PdvComandaItem(
            cobranca_id=cobranca.id,
            produto_id=int(produto_id),
            quantidade=quantidade,
            preco_unitario=v_unit,
            valor_total=v_unit * quantidade
        )

        if hasattr(novo_item, 'empresa_id'):
            novo_item.empresa_id = cobranca.empresa_id

        if hasattr(novo_item, 'origem_lancamento'):
            novo_item.origem_lancamento = 'AUTO_COMPRA'
        elif hasattr(novo_item, 'origem_item'):
            novo_item.origem_item = 'AUTO_COMPRA'

        db.session.add(novo_item)
        db.session.commit()  # <-- O item já está garantido e salvo no banco aqui!

        # 5. Tentativa segura de atualização dos totais (isolada para nunca travar a resposta)
        try:
            total_itens = db.session.query(
                db.func.sum(PdvComandaItem.valor_total)
            ).filter(PdvComandaItem.cobranca_id == cobranca.id).scalar() or 0.0

            cobranca.valor_bruto = float(total_itens)

            # Tratamento seguro caso os atributos de desconto/acréscimo não existam na model
            val_desc = float(getattr(cobranca, 'valor_desconto', 0.0) or 0.0)
            val_acres = float(getattr(cobranca, 'valor_acrescimo', 0.0) or 0.0)
            cobranca.valor_liquido = float(total_itens) - val_desc + val_acres

            db.session.commit()
        except Exception as err_tot:
            db.session.rollback()
            print(f"[AUTO-COMPRA AVISO NÃO CRÍTICO] Erro ao recalcular totais da cobrança {cobranca.id}: {err_tot}")

        # Retorno de sucesso garantido para o JavaScript recarregar a tela limpo
        return jsonify({
            'success': True,
            'message': 'Item adicionado à sua comanda com sucesso!',
            'item_id': novo_item.id
        }), 200

    except Exception as e:
        db.session.rollback()
        import traceback
        traceback.print_exc()
        return jsonify({
            'success': False,
            'message': f'Erro ao registrar produto: {str(e)}'
        }), 400


@agenda_bp.route('/api/caixa/liquidar-comanda/<int:cobranca_id>', methods=['POST'])
@login_required
def liquidar_comanda(cobranca_id):
    cobranca = Cobranca.query.get_or_404(cobranca_id)

    if cobranca.status == 'PAGO':
        return jsonify({'success': False, 'message': 'Esta comanda já foi liquidada.'}), 400

    data = request.get_json() or {}
    forma_pagamento = data.get('forma_pagamento', 'PIX')  # Ex: PIX, CARTAO_CREDITO, CARTAO_DEBITO, DINHEIRO
    valor_recebido = float(data.get('valor_recebido', cobranca.valor_liquido))

    # 1. Registra o pagamento na tabela associada
    pagamento = CobrancaPagamento(
        cobranca_id=cobranca.id,
        forma_pagamento=forma_pagamento,
        valor_pago=valor_recebido,
        status='CONFIRMADO',
        data_pagamento=datetime.now()
    )
    db.session.add(pagamento)

    # 2. Recalcula o saldo da cobrança (Muda status para PAGO se valor_pago >= valor_liquido)
    novo_status = cobranca.recalcular_saldos()

    # 3. Se a cobrança veio de um agendamento, podemos atualizar/finalizar o agendamento
    if cobranca.origem_tipo == 'AGENDAMENTO' and cobranca.origem_id:
        agendamento = AghAgendamento.query.get(cobranca.origem_id)
        if agendamento and novo_status == 'PAGO':
            agendamento.status = 'finalizado'  # ou 'concluido'

    db.session.commit()

    return jsonify({
        'success': True,
        'message': f'Comanda #{cobranca.codigo_transacao} liquidada com sucesso!',
        'status': cobranca.status,
        'total_pago': float(cobranca.valor_pago)
    })


def _serializar_item_comanda(item):
    # Trata nome do produto de forma flexível pelas colunas da model
    nome = getattr(item, 'nome_produto', None) or getattr(item, 'descricao_item', None) or getattr(item, 'descricao',
                                                                                                   'Produto')

    return {
        'id': item.id,
        'produto_id': item.produto_id,
        'descricao': nome,
        'quantidade': item.quantidade,
        'preco_unitario': float(item.preco_unitario or 0.0),
        'valor_total': float(item.valor_total or 0.0),
        'origem': getattr(item, 'origem_item', None) or getattr(item, 'origem_lancamento', 'PDV')
    }


@agenda_bp.route('/empresa/atendido/<int:agendamento_id>/foto', methods=['GET'])
def obter_detalhes_e_foto_atendido(agendamento_id):
    """
    Rota completa para buscar a URL da foto (via ModVinculoModulo)
    e os dados cadastrais/do agendamento para o modal da empresa.
    """
    agendamento = AghAgendamento.query.get(agendamento_id)
    if not agendamento or not agendamento.cliente_id:
        return jsonify({'sucesso': False, 'mensagem': 'Agendamento ou cliente não encontrado.'}), 404

    url_foto = None
    nome_cliente = "Cliente"
    telefone_cliente = "--"

    try:
        cliente_cadastro = ModCadastroCliente.query.filter_by(id=str(agendamento.cliente_id)).first()

        if cliente_cadastro:
            nome_cliente = getattr(cliente_cadastro, 'nome', 'Cliente')
            telefone_cliente = getattr(cliente_cadastro, 'whatsapp', None) or getattr(cliente_cadastro, 'telefone',
                                                                                      '--')

            if cliente_cadastro.status_conta == 'ativo' and cliente_cadastro.cpf_hash:
                vinculo_modulo = ModVinculoModulo.obter_vinculo_cliente(
                    modulo_slug='agenda',
                    cpf_hash=cliente_cadastro.cpf_hash,
                    email=cliente_cadastro.email
                )

                if vinculo_modulo:
                    url_foto = vinculo_modulo.url_foto_perfil
                else:
                    vinculo_por_cpf = ModVinculoModulo.query.filter_by(
                        modulo_slug='agenda',
                        cpf_hash=cliente_cadastro.cpf_hash,
                        ativo=True
                    ).first()
                    if vinculo_por_cpf:
                        url_foto = vinculo_por_cpf.url_foto_perfil

    except Exception as e:
        print(f"⚠️ [DETALHES ATENDIDO] Erro ao resolver dados para o agendamento {agendamento_id}: {e}")

    # Extrai dados do primeiro item do agendamento ou do próprio agendamento
    primeiro_item = agendamento.itens[0] if hasattr(agendamento, 'itens') and agendamento.itens else None
    nome_servico = getattr(primeiro_item, 'nome_servico', 'Atendimento') if primeiro_item else 'Atendimento'
    valor_total = float(getattr(agendamento, 'valor_total', 0) or 0)
    hora_formatada = agendamento.data_hora_inicio.strftime('%H:%M') if agendamento.data_hora_inicio else '--:--'
    observacoes = getattr(agendamento, 'observacoes', None) or 'Nenhuma observação registrada.'

    return jsonify({
        'sucesso': True,
        'agendamento_id': agendamento_id,
        'cliente_nome': nome_cliente,
        'cliente_telefone': telefone_cliente,
        'url_foto_perfil': url_foto,
        'hora': hora_formatada,
        'valor': f"R$ {valor_total:,.2f}".replace(',', 'X').replace('.', ',').replace('X', '.'),
        'servico': nome_servico,
        'observacoes': observacoes
    }), 200


# ==========================================
# ROTAS DA API DE AVALIAÇÃO MULTIPROFISSIONAL
# ==========================================

@agenda_bp.route('/agenda/api/agendamento/<int:agendamento_id>/dados-avaliacao', methods=['GET'])
@agenda_bp.route('/api/agendamento/<int:agendamento_id>/dados-avaliacao', methods=['GET'])
@login_required
def obter_dados_avaliacao_cliente(agendamento_id):
    print(f"🎯 [SUCESSO GET] Buscando dados de avaliação para o ID: {agendamento_id}")

    agendamento = AghAgendamento.query.get(agendamento_id)
    if not agendamento:
        return jsonify({'sucesso': False, 'mensagem': 'Agendamento não encontrado'}), 404

    empresa = getattr(agendamento, 'empresa', None) or EseEmpresa.query.get(agendamento.empresa_id)
    colaboradores_map = {}

    for item in agendamento.itens:
        if str(getattr(item, 'status_item', '')).lower() == 'cancelado':
            continue

        colab_id = getattr(item, 'colaborador_id_contrato', None) or getattr(item, 'profissional_id', None)
        if not colab_id:
            continue

        colab_id_str = str(colab_id)
        prof_obj = getattr(item, 'profissional', None)
        nome_prof = (
                getattr(item, 'nome_profissional', None) or
                getattr(prof_obj, 'nome', None) or
                'Profissional'
        )

        foto_prof = None
        if prof_obj:
            foto_prof = (
                    getattr(prof_obj, 'url_foto_profissional', None) or
                    getattr(prof_obj, 'foto_url', None) or
                    getattr(prof_obj, 'url_foto', None) or
                    getattr(prof_obj, 'foto', None)
            )

        nome_servico = getattr(item, 'nome_servico', None) or getattr(getattr(item, 'servico', None), 'nome', 'Serviço')

        if colab_id_str not in colaboradores_map:
            colaboradores_map[colab_id_str] = {
                'colaborador_id': colab_id_str,
                'nome': nome_prof,
                'foto': foto_prof,
                'servicos': []
            }

        if nome_servico not in colaboradores_map[colab_id_str]['servicos']:
            colaboradores_map[colab_id_str]['servicos'].append(nome_servico)

    return jsonify({
        'sucesso': True,
        'agendamento_id': agendamento_id,
        'empresa_nome': getattr(empresa, 'nome', 'Estabelecimento') if empresa else 'Estabelecimento',
        'colaboradores': list(colaboradores_map.values())
    }), 200


@agenda_bp.route('/api/agendamento/<int:agendamento_id>/salvar-avaliacoes-multiplas', methods=['POST'])
@login_required
@csrf.exempt
def salvar_avaliacoes_atendimento_multiplo(agendamento_id):
    try:
        data = request.get_json(force=True, silent=True)
        print(f"📥 [PAYLOAD RECEBIDO] Tipo: {type(data)} | Dados: {data}")

        if not data:
            return jsonify({'sucesso': False, 'mensagem': 'Payload vazio ou JSON inválido.'}), 400

        avaliacoes = data.get('avaliacoes', [])
        if not avaliacoes and isinstance(data, list):
            avaliacoes = data

        if not avaliacoes:
            return jsonify({'sucesso': False, 'mensagem': 'Nenhuma avaliação informada.'}), 400

        agendamento = AghAgendamento.query.get_or_404(agendamento_id)
        cliente_id = getattr(agendamento, 'cliente_id', None) or str(current_user.id)
        empresa_id = getattr(agendamento, 'empresa_id', None) or session.get('empresa_id') or 2

        for item_av in avaliacoes:
            colab_id = item_av.get('colaborador_id')
            nota = int(item_av.get('nota_profissional') or item_av.get('nota') or 5)
            comentario = item_av.get('comentario', '')

            # Busca o ID do cargo diretamente do contrato do colaborador
            cargo_id_val = None
            if colab_id:
                try:
                    colaborador_obj = ColaboradorContrato.query.get(int(colab_id))
                    if colaborador_obj:
                        cargo_id_val = colaborador_obj.id_cargo
                except Exception as err_cargo:
                    print(f"⚠️ [AVISO] Erro ao buscar id_cargo do colaborador {colab_id}: {err_cargo}")

            nova_avaliacao = AvaliacaoUniversal(
                modulo_origem='agenda',
                origem_id=agendamento.id,
                cliente_id=str(cliente_id),
                colaborador_contrato_id=int(colab_id) if colab_id else None,
                empresa_id=int(empresa_id),
                nota=nota,
                comentario=comentario,
                cargo_id=cargo_id_val
                # Passando o ID puro e simples! (Ajuste para 'cargo_id' se esse for o nome da coluna na model)
            )
            db.session.add(nova_avaliacao)

        db.session.commit()
        print(f"✅ [SUCESSO POST] Avaliações e cargos salvos para o agendamento {agendamento_id}")
        return jsonify({'sucesso': True, 'mensagem': 'Avaliações registradas com sucesso!'}), 200

    except Exception as e:
        db.session.rollback()
        import traceback
        traceback.print_exc()  # Imprime o rastro completo no console do Flask
        return jsonify({'sucesso': False, 'mensagem': f'Erro interno: {str(e)}'}), 500


@agenda_bp.route('/indicadores-desempenho/<int:empresa_id>', methods=['GET'])
@login_required
def painel_indicadores_desempenho(empresa_id):
    # Se o template enviou 0 ou não identificou o local na URL:
    if empresa_id == 0:
        local_sessao = session.get('local_id_atual')
        if local_sessao:
            empresa_id = local_sessao
        else:
            # Busca o primeiro contrato ativo do usuário para descobrir o local
            contrato = ColaboradorContrato.query.filter_by(
                id_cadastro_cliente=str(current_user.id),
                status_profissional='ativo'
            ).first()
            if contrato:
                empresa_id = contrato.id_local

    if not empresa_id:
        flash("Empresa não identificada para exibição dos relatórios.", "warning")
        return redirect(url_for('agenda.dashboard_cliente'))

    # Busca a empresa para checar a soberania do proprietário
    ese_empresa = EseEmpresa.query.get_or_404(empresa_id)

    usuario_uuid = str(getattr(current_user, 'id', getattr(current_user, 'uuid', ''))).strip().lower()
    user_id_candidatos = [usuario_uuid, str(getattr(current_user, 'id', '')),
                          str(getattr(current_user, 'usuario_id', ''))]
    user_id_candidatos = [val for val in user_id_candidatos if val]

    is_super_admin = bool(getattr(current_user, 'is_admin', False))

    # 👑 Verificação de Soberania (Proprietário Direto cadastrado na EseEmpresa ou Admin Global)
    proprietario_empresa_id = str(getattr(ese_empresa, 'proprietario_id', ''))
    eh_proprietario_direto = proprietario_empresa_id in user_id_candidatos

    # Busca o contrato do colaborador logado nesta empresa (caso exista)
    contrato_colaborador = ColaboradorContrato.query.filter(
        ColaboradorContrato.id_local == empresa_id,
        ColaboradorContrato.id_cadastro_cliente.in_(user_id_candidatos)
    ).filter_by(status_profissional='ativo').first()

    papel_nivel = contrato_colaborador.papel_nivel if (
                contrato_colaborador and contrato_colaborador.papel_nivel is not None) else 0

    # 🔒 Regra isolada e estrita para este painel (Soberano 999 / Dono / Admin / Nível >= 600)
    pode_gerenciar = eh_proprietario_direto or is_super_admin or (papel_nivel >= 600)

    # Se não for gestor soberano nem tiver contrato ativo, bloqueia
    if not pode_gerenciar and not contrato_colaborador:
        flash("Você não tem permissão para acessar este painel nesta empresa.", "warning")
        return redirect(url_for('agenda.dashboard_cliente'))

    meu_contrato_id = contrato_colaborador.id if contrato_colaborador else None

    # 📌 Filtros de Período
    hoje_str = datetime.now().strftime('%Y-%m-%d')
    data_inicio_str = request.args.get('data_inicio', hoje_str)
    data_fim_str = request.args.get('data_fim', hoje_str)

    try:
        data_inicio = datetime.strptime(data_inicio_str, '%Y-%m-%d').date()
        data_fim = datetime.strptime(data_fim_str, '%Y-%m-%d').date()
    except ValueError:
        data_inicio = datetime.now().date()
        data_fim = datetime.now().date()

    inicio_dt = datetime.combine(data_inicio, time.min)
    fim_dt = datetime.combine(data_fim, time.max)

    # 📌 Tratativa do Select de Profissionais (Isolada)
    if pode_gerenciar:
        lista_colaboradores = ColaboradorContrato.query.filter_by(
            id_local=empresa_id,
            status_profissional='ativo'
        ).all()
        profissional_id_filtro = request.args.get('profissional_id', type=int)
    else:
        # Colaborador comum (ex: nível 500): restrito estritamente a si mesmo
        lista_colaboradores = [contrato_colaborador] if contrato_colaborador else []
        profissional_id_filtro = meu_contrato_id

    # Resolução dos nomes de exibição
    for c in lista_colaboradores:
        nome_resolvido = None
        for attr in ['nome', 'nome_completo', 'apelido']:
            if hasattr(c, attr) and getattr(c, attr):
                nome_resolvido = getattr(c, attr)
                break
        if not nome_resolvido and hasattr(c, 'usuario') and c.usuario and hasattr(c.usuario, 'nome'):
            nome_resolvido = c.usuario.nome
        if not nome_resolvido:
            nome_resolvido = f"Profissional #{c.id}"
        setattr(c, 'nome_exibicao', nome_resolvido)

    # 📌 Consulta dos Itens de Agendamento (inclui agendamentos de balcão / origem manual)
    query_itens = db.session.query(AghAgendamentoItem).join(
        AghAgendamento, AghAgendamentoItem.agendamento_id == AghAgendamento.id
    ).filter(
        AghAgendamento.empresa_id == empresa_id,
        AghAgendamento.status != 'cancelado',
        AghAgendamentoItem.data_hora_inicio >= inicio_dt,
        AghAgendamentoItem.data_hora_inicio <= fim_dt
    )

    # Blindagem do filtro para colaboradores comuns
    if not pode_gerenciar and meu_contrato_id:
        query_itens = query_itens.filter(
            (AghAgendamentoItem.colaborador_id_contrato == str(meu_contrato_id)) |
            (AghAgendamentoItem.colaborador_id_contrato == meu_contrato_id)
        )
    elif profissional_id_filtro:
        query_itens = query_itens.filter(
            (AghAgendamentoItem.colaborador_id_contrato == str(profissional_id_filtro)) |
            (AghAgendamentoItem.colaborador_id_contrato == profissional_id_filtro)
        )

    itens_brutos = query_itens.all()

    # Busca em lote dos nomes dos serviços e da fila de ativação (balcão)
    servico_ids_unicos = list(set(item.servico_id for item in itens_brutos if item.servico_id))
    mapa_servicos = {}
    if servico_ids_unicos:
        servicos_objs = EseServicoOferecido.query.filter(EseServicoOferecido.id.in_(servico_ids_unicos)).all()
        for s in servicos_objs:
            nome_srv = getattr(s, 'nome', None) or getattr(s, 'titulo', None) or f"Serviço #{s.id}"
            mapa_servicos[s.id] = nome_srv

    agendamento_ids_unicos = list(set(item.agendamento_id for item in itens_brutos if getattr(item, 'agendamento_id', None)))
    mapa_fila_balcao = {}
    if agendamento_ids_unicos and 'ModFilaAtivacaoCliente' in globals() and hasattr(ModFilaAtivacaoCliente, 'agendamento_id'):
        registros_fila = ModFilaAtivacaoCliente.query.filter(
            ModFilaAtivacaoCliente.agendamento_id.in_(agendamento_ids_unicos)
        ).order_by(ModFilaAtivacaoCliente.id.asc()).all()
        for reg in registros_fila:
            if reg.agendamento_id is not None and getattr(reg, 'nome', None):
                mapa_fila_balcao[int(reg.agendamento_id)] = str(reg.nome).strip()

    total_atendimentos = len(itens_brutos)
    concluidos = 0
    saldo_minutos_total = 0
    total_balcao = 0
    itens_processados = []

    for item in itens_brutos:
        ag_obj = getattr(item, 'agendamento', None)
        tipo_origem = str(getattr(ag_obj, 'tipo_origem', 'online') or 'online').strip().lower()
        eh_balcao = (tipo_origem in {'avulso', 'manual'})
        if eh_balcao:
            total_balcao += 1

        cliente_obj = getattr(ag_obj, 'cliente', None)
        nome_cliente = (
                getattr(cliente_obj, 'nome', None)
                or getattr(cliente_obj, 'razao_social', None)
                or (mapa_fila_balcao.get(int(item.agendamento_id)) if (eh_balcao and item.agendamento_id) else None)
                or ("Cliente Avulso" if eh_balcao else "Cliente")
        )

        is_concluido = item.status_item in ['finalizado', 'concluido', 'concluído']
        if is_concluido:
            concluidos += 1

        desvio_minutos = None
        if item.data_hora_fim and item.data_hora_fim_real:
            delta = (item.data_hora_fim_real - item.data_hora_fim).total_seconds() / 60
            desvio_minutos = int(delta)
            saldo_minutos_total += (-desvio_minutos)

        nome_srv = mapa_servicos.get(item.servico_id, f"Serviço #{item.servico_id}")

        itens_processados.append({
            'item': item,
            'data_hora_inicio': item.data_hora_inicio,
            'status_item': item.status_item,
            'data_hora_fim': item.data_hora_fim,
            'data_hora_fim_real': item.data_hora_fim_real,
            'nome_servico': nome_srv,
            'desvio_minutos': desvio_minutos,
            'tipo_origem': tipo_origem,
            'eh_balcao': eh_balcao,
            'cliente_nome': nome_cliente
        })

    return render_template(
        'agenda/painel_indicadores_desempenho.html',
        empresa_id=empresa_id,
        empresa=ese_empresa,
        pode_gerenciar=pode_gerenciar,
        meu_contrato_id=meu_contrato_id,
        lista_colaboradores=lista_colaboradores,
        profissional_id_filtro=profissional_id_filtro,
        data_inicio=data_inicio_str,
        data_fim=data_fim_str,
        total_atendimentos=total_atendimentos,
        concluidos=concluidos,
        saldo_minutos_total=saldo_minutos_total,
        total_balcao=total_balcao,
        itens_realizados=itens_processados
    )


from flask import request, jsonify, flash, redirect, url_for
from werkzeug.utils import secure_filename
import os


@agenda_bp.route('/meus-beneficiarios', methods=['GET'])
@login_required
def listar_beneficiarios():
    """📌 Exibe a listagem de beneficiários (humanos, pets e veículos) do titular logado."""
    cliente_id_str = str(getattr(current_user, 'id', ''))

    # Busca os beneficiários ativos vinculados a este cliente titular
    beneficiarios = ClienteBeneficiario.query.filter_by(
        cliente_id=cliente_id_str,
        ativo=True
    ).all()

    return render_template(
        'agenda/beneficiarios.html',
        beneficiarios=beneficiarios,
        cliente = cliente_id_str
    )


@agenda_bp.route('/beneficiarios/salvar', methods=['POST'])
@login_required
def salvar_beneficiario():
    """📌 Processa o cadastro ou edição de um beneficiário com tratamento robusto de upload, hash e persona."""
    from feedin.modules.auth.models import ModCadastroCliente
    import hashlib
    import os
    import uuid
    from flask import current_app

    print("🔍 [DEBUG UPLOAD - INICIO]")
    print(f"   -> request.files: {request.files}")
    print(f"   -> request.form: {request.form}")

    cliente_id_str = str(getattr(current_user, 'id', ''))
    cliente_atual = ModCadastroCliente.query.get(cliente_id_str)

    if not cliente_atual:
        flash('Perfil de cliente não encontrado.', 'danger')
        return redirect(url_for('agenda.listar_beneficiarios'))

    beneficiario_id_raw = request.form.get('beneficiario_id')
    tipo_persona = request.form.get('tipo_persona', 'humano')
    nome = request.form.get('nome')
    documento = request.form.get('documento_identificador', '').strip()
    data_nasc = request.form.get('data_nascimento_ou_ano')
    ano_fab = request.form.get('ano_fab_veiculo')
    especie_marca = request.form.get('especie_marca')
    raca_modelo = request.form.get('raca_modelo')

    if not nome:
        flash('O nome do beneficiário é obrigatório.', 'warning')
        return redirect(url_for('agenda.listar_beneficiarios'))

    # Validação apenas para veículo (onde a placa é indispensável)
    if tipo_persona == 'veiculo' and not documento:
        flash('A placa do veículo é obrigatória.', 'warning')
        return redirect(url_for('agenda.listar_beneficiarios'))

    # Tratamento e Hash do CPF (caso preenchido para humano)
    documento_final = documento if documento else None
    cpfhash_val = getattr(cliente_atual, 'cpf_hash', 'hash_padrao')

    if tipo_persona == 'humano' and documento:
        cpf_limpo = "".join(filter(str.isdigit, documento))
        if len(cpf_limpo) == 11:
            documento_hash = hashlib.sha256(cpf_limpo.encode('utf-8')).hexdigest()
            documento_final = documento_hash
            cpfhash_val = documento_hash

    # Tratamento seguro do ID do beneficiário para edição ou novo registro
    if beneficiario_id_raw and beneficiario_id_raw.strip():
        try:
            beneficiario_id = int(beneficiario_id_raw)
        except ValueError:
            flash('ID de beneficiário inválido.', 'danger')
            return redirect(url_for('agenda.listar_beneficiarios'))

        beneficiario = ClienteBeneficiario.query.get_or_404(beneficiario_id)
        if beneficiario.cliente_id != cliente_atual.id:
            flash('Acesso não autorizado.', 'danger')
            return redirect(url_for('agenda.listar_beneficiarios'))
    else:
        beneficiario = ClienteBeneficiario(
            cliente_id=cliente_atual.id,
            cpfhash_titular=cpfhash_val
        )

    beneficiario.tipo_persona = tipo_persona
    beneficiario.nome = nome
    beneficiario.documento_identificador = documento_final

    # Atributos específicos baseados na classe da persona
    if tipo_persona == 'veiculo':
        beneficiario.ano_fab_veiculo = int(ano_fab) if ano_fab else None
        beneficiario.data_nascimento_ou_ano = None
        beneficiario.especie_marca = especie_marca
        beneficiario.raca_modelo = raca_modelo
    elif tipo_persona == 'pet':
        beneficiario.ano_fab_veiculo = None
        beneficiario.especie_marca = especie_marca
        beneficiario.raca_modelo = raca_modelo
        if data_nasc:
            from datetime import datetime
            try:
                beneficiario.data_nascimento_ou_ano = datetime.strptime(data_nasc, '%Y-%m-%d').date()
            except ValueError:
                beneficiario.data_nascimento_ou_ano = None
        else:
            beneficiario.data_nascimento_ou_ano = None
    else: # Humano
        beneficiario.ano_fab_veiculo = None
        beneficiario.especie_marca = None
        beneficiario.raca_modelo = None
        if data_nasc:
            from datetime import datetime
            try:
                beneficiario.data_nascimento_ou_ano = datetime.strptime(data_nasc, '%Y-%m-%d').date()
            except ValueError:
                beneficiario.data_nascimento_ou_ano = None
        else:
            beneficiario.data_nascimento_ou_ano = None

    # =========================================================================
    # 📸 UPLOAD E OTIMIZAÇÃO DA FOTO DO BENEFICIÁRIO (PADRÃO WEBP 800x800)
    # =========================================================================
    arquivo_foto = request.files.get('foto_perfil')

    if arquivo_foto and arquivo_foto.filename:
        # Substitui o save cru pela função isolada de otimização
        caminho_relativo = salvar_imagem_beneficiario(arquivo_foto)
        if caminho_relativo:
            beneficiario.foto_perfil = caminho_relativo
    else:
        if not beneficiario_id_raw:
            beneficiario.foto_perfil = None

    if not beneficiario_id_raw:
        db.session.add(beneficiario)

    db.session.commit()
    flash('Beneficiário salvo com sucesso!', 'success')
    return redirect(url_for('agenda.listar_beneficiarios'))


@agenda_bp.route('/beneficiarios/desvincular/<int:id>', methods=['POST'])
@login_required
def desvincular_beneficiario(id):
    """📌 Remove o vínculo do beneficiário alterando a flag ativo para False."""
    from feedin.modules.auth.models import ModCadastroCliente

    beneficiario = ClienteBeneficiario.query.get_or_404(id)

    # Garante que pertence ao cliente logado
    if str(beneficiario.cliente_id) != str(current_user.id):
        flash('Acesso não autorizado.', 'danger')
        return redirect(url_for('agenda.listar_beneficiarios'))

    beneficiario.ativo = False
    db.session.commit()

    flash('Beneficiário desvinculado com sucesso.', 'info')
    return redirect(url_for('agenda.listar_beneficiarios'))


@agenda_bp.route('/meus-contatos', methods=['GET'])
@login_required
def listar_contatos_cliente():
    """📌 Tela de Gerenciamento de Canais de Contato e Preferências (Padrão UUID CHAR(36))"""
    # Resgate estrito do ID como string (CHAR(36) do UUID do usuário/cliente)
    cliente_id = str(getattr(current_user, 'id', getattr(current_user, 'uuid', ''))).strip().lower()

    # Se houver um perfil específico vinculado, prioriza o id dele se também for UUID/String
    cliente_atual = getattr(current_user, 'cliente_perfil', None)
    if cliente_atual and hasattr(cliente_atual, 'id'):
        cliente_id = str(cliente_atual.id).strip().lower()

    contatos = ClienteContato.query.filter_by(cliente_id=cliente_id).all()

    return render_template('agenda/meus_contatos.html', contatos=contatos)


@agenda_bp.route('/meus-contatos/salvar', methods=['POST'])
@login_required
def salvar_contato_cliente():
    """📌 Processa adição ou edição de um canal de contato (Padrão UUID CHAR(36))"""
    cliente_id = str(getattr(current_user, 'id', getattr(current_user, 'uuid', ''))).strip().lower()
    cliente_atual = getattr(current_user, 'cliente_perfil', None)
    if cliente_atual and hasattr(cliente_atual, 'id'):
        cliente_id = str(cliente_atual.id).strip().lower()

    contato_id = request.form.get('contato_id')
    tipo = request.form.get('tipo', 'whatsapp')
    valor = request.form.get('valor')
    rotulo = request.form.get('rotulo', 'Pessoal')
    aceita_notif = True if request.form.get('aceita_notificacao') == 'on' else False
    is_padrao = True if request.form.get('is_padrao') == 'on' else False

    if not valor:
        flash('O valor do contato (número ou e-mail) é obrigatório.', 'warning')
        return redirect(url_for('agenda.listar_contatos_cliente'))

    # Se este foi marcado como padrão, desmarca os outros do mesmo cliente (usando string CHAR(36))
    if is_padrao:
        ClienteContato.query.filter_by(cliente_id=cliente_id).update({'is_padrao': False})

    if contato_id:
        contato = ClienteContato.query.get_or_404(contato_id)
        if str(contato.cliente_id).strip().lower() != cliente_id:
            flash('Acesso negado.', 'danger')
            return redirect(url_for('agenda.listar_contatos_cliente'))
    else:
        contato = ClienteContato(cliente_id=cliente_id)

    contato.tipo = tipo
    contato.valor = valor
    contato.rotulo = rotulo
    contato.aceita_notificacao = aceita_notif
    contato.is_padrao = is_padrao

    if not contato_id:
        db.session.add(contato)

    db.session.commit()
    flash('Canal de contato salvo com sucesso!', 'success')
    return redirect(url_for('agenda.listar_contatos_cliente'))


def calcular_idade(data_nascimento):
    if not data_nascimento:
        return None
    hoje = date.today()
    return hoje.year - data_nascimento.year - ((hoje.month, hoje.day) < (data_nascimento.month, data_nascimento.day))


@agenda_bp.route('/api/prontuario/cliente', methods=['GET'])
def get_prontuario_cliente():
    try:
        cliente_id = request.args.get('cliente_id')
        beneficiario_id = request.args.get('beneficiario_id')
        agendamento_atual_id = request.args.get('agendamento_id')

        if not cliente_id or str(cliente_id).strip() in ('None', 'undefined', ''):
            return jsonify({'sucesso': False, 'mensagem': 'ID do cliente titular é obrigatório.'}), 400

        cliente_id_str = str(cliente_id).strip()

        # --- RESOLUÇÃO DO ESTABELECIMENTO ATUAL ---
        empresa_id_filtro = None
        raw_empresa_id = request.args.get('empresa_id')
        if raw_empresa_id and str(raw_empresa_id).strip().isdigit():
            empresa_id_filtro = int(str(raw_empresa_id).strip())
        elif agendamento_atual_id and str(agendamento_atual_id).strip().isdigit():
            ag_atual = AghAgendamento.query.get(int(str(agendamento_atual_id).strip()))
            if ag_atual and getattr(ag_atual, 'empresa_id', None):
                empresa_id_filtro = int(ag_atual.empresa_id)
        elif session.get('empresa_id') and str(session.get('empresa_id')).strip().isdigit():
            empresa_id_filtro = int(str(session.get('empresa_id')).strip())

        # --- BUSCA DO TITULAR ---
        titular = ModCadastroCliente.query.get(cliente_id_str)
        if not titular:
            titular = ModCadastroCliente.query.filter(ModCadastroCliente.id == cliente_id_str).first()

        if not titular:
            return jsonify({'sucesso': False, 'mensagem': 'Cliente titular não encontrado.'}), 404

        # --- BUSCA DO BENEFICIÁRIO (SE HOUVER) ---
        beneficiario = None
        if beneficiario_id and str(beneficiario_id).strip() not in ('None', 'undefined', '', 'None'):
            benef_str = str(beneficiario_id).strip()
            if benef_str.isdigit():
                beneficiario = ClienteBeneficiario.query.get(int(benef_str))
            if not beneficiario:
                beneficiario = ClienteBeneficiario.query.filter(ClienteBeneficiario.id == benef_str).first()

        atendido = beneficiario if beneficiario else titular
        is_beneficiario = beneficiario is not None

        tipo_persona_raw = getattr(atendido, 'tipo_persona', 'humano') if is_beneficiario else 'humano'
        tipo_persona = str(tipo_persona_raw).lower().strip()

        # --- TRATAMENTO DE DATAS E IDADE ---
        dt_nasc = (
            getattr(atendido, 'data_nascimento_ou_ano', None)
            if is_beneficiario
            else getattr(atendido, 'data_nascimento', None)
        )
        is_aniversario_hoje = False
        nascimento_fmt = "Não informado"

        if dt_nasc:
            if isinstance(dt_nasc, str):
                try:
                    dt_nasc = datetime.strptime(dt_nasc, '%Y-%m-%d').date()
                except ValueError:
                    pass

            if isinstance(dt_nasc, (date, datetime)):
                hoje = date.today()
                is_aniversario_hoje = (dt_nasc.month == hoje.month and dt_nasc.day == hoje.day)

                if tipo_persona == 'veiculo':
                    ano_fab = getattr(atendido, 'ano_fab_veiculo', None)
                    nascimento_fmt = f"Ano {ano_fab}" if ano_fab else f"Ano {dt_nasc.year}"
                else:
                    idade = calcular_idade(dt_nasc)
                    nascimento_fmt = (
                        f"{dt_nasc.strftime('%d/%m/%Y')} ({idade} anos)"
                        if idade is not None
                        else dt_nasc.strftime('%d/%m/%Y')
                    )
        elif tipo_persona == 'veiculo':
            ano_fab = getattr(atendido, 'ano_fab_veiculo', None)
            nascimento_fmt = f"Ano {ano_fab}" if ano_fab else "Ano N/I"

        # --- CONTROLE DOS CAMPOS ESPECÍFICOS POR TIPO DE PERSONA ---
        rotulo_secundario_1 = None
        valor_secundario_1 = None
        rotulo_secundario_2 = None
        valor_secundario_2 = None
        exibir_bloco_secundario = False

        if tipo_persona == 'pet':
            exibir_bloco_secundario = True
            rotulo_secundario_1 = "Espécie"
            valor_secundario_1 = getattr(atendido, 'especie_marca', None) or "Não informada"
            rotulo_secundario_2 = "Raça"
            valor_secundario_2 = getattr(atendido, 'raca_modelo', None) or "Não informada"
        elif tipo_persona == 'veiculo':
            exibir_bloco_secundario = True
            rotulo_secundario_1 = "Marca"
            valor_secundario_1 = getattr(atendido, 'especie_marca', None) or "Não informada"
            rotulo_secundario_2 = "Modelo"
            valor_secundario_2 = getattr(atendido, 'raca_modelo', None) or "Não informada"
        else:
            if not is_beneficiario:
                exibir_bloco_secundario = True

                # 1. Estado Civil
                rotulo_secundario_1 = "Estado Civil"
                val_ec = "Não informado"
                if getattr(atendido, 'rel_estado_civil', None):
                    val_ec = getattr(atendido.rel_estado_civil, 'estado_civil', 'Não informado')
                elif getattr(atendido, 'estado_civil', None) and str(atendido.estado_civil).isdigit():
                    from feedin.models import EstadoCivil
                    ec_obj = EstadoCivil.query.get(int(atendido.estado_civil))
                    if ec_obj:
                        val_ec = ec_obj.estado_civil
                valor_secundario_1 = val_ec

                # 2. Gênero
                rotulo_secundario_2 = "Gênero"
                val_gen = "Não informado"
                if getattr(atendido, 'rel_genero', None):
                    val_gen = getattr(atendido.rel_genero, 'genero', 'Não informado')
                elif getattr(atendido, 'genero', None) and str(atendido.genero).isdigit():
                    from feedin.models import Generos
                    gen_obj = Generos.query.get(int(atendido.genero))
                    if gen_obj:
                        val_gen = gen_obj.genero
                valor_secundario_2 = val_gen
            else:
                exibir_bloco_secundario = False

        # --- AVALIAÇÃO INTERNA ---
        avaliacao_val = getattr(atendido, 'avaliacao_interna', None)
        if not avaliacao_val and is_beneficiario and titular:
            avaliacao_val = getattr(titular, 'avaliacao_interna', 5.0)
        avaliacao_fmt = f"{float(avaliacao_val or 5.0):.1f}"

        # 🟢 BUSCA DA FOTO OFICIAL NO VÍNCULO DE MÓDULO (ModVinculoModulo)
        foto_url_vinculo = None
        cpf_hash_titular = getattr(titular, 'cpf_hash', None)
        if cpf_hash_titular:
            vinculo_mod = ModVinculoModulo.query.filter_by(
                cpf_hash=cpf_hash_titular,
                modulo_slug='agenda'
            ).first()
            if vinculo_mod and hasattr(vinculo_mod, 'url_foto_perfil'):
                foto_url_vinculo = vinculo_mod.url_foto_perfil

        # --- FOTO E TELEFONE ---
        if not is_beneficiario and foto_url_vinculo:
            foto_url = foto_url_vinculo
        else:
            foto_url = (
                atendido.url_foto
                if (is_beneficiario and hasattr(atendido, 'url_foto'))
                else (getattr(atendido, 'foto_url', None) or getattr(atendido, 'foto', None))
            )

        telefone = getattr(atendido, 'telefone', None) or getattr(atendido, 'whatsapp', None)
        usa_telefone_titular = False
        if is_beneficiario:
            tel_titular = getattr(titular, 'telefone', None) or getattr(titular, 'whatsapp', None)
            if tel_titular:
                telefone = tel_titular
                usa_telefone_titular = True

        cliente_desde = (
            getattr(atendido, 'criado_em', None)
            or getattr(atendido, 'created_at', None)
            or getattr(atendido, 'data_cadastro', None)
        )
        cliente_desde_fmt = (
            cliente_desde.strftime('%d/%m/%Y')
            if cliente_desde and hasattr(cliente_desde, 'strftime')
            else "--/--/----"
        )

        # --- 🔍 DIAGNÓSTICO E LOGS DE AUDITORIA DE BUSCA ---
        id_busca_obs = str(beneficiario.id) if is_beneficiario else str(titular.id)

        query_total = AghAgendamentoEncerramento.query.filter(
            AghAgendamentoEncerramento.usuario_id == id_busca_obs
        )
        if empresa_id_filtro is not None:
            query_total = query_total.filter(
                AghAgendamentoEncerramento.empresa_id == empresa_id_filtro
            )
        total_encerramentos = query_total.count()

        if total_encerramentos == 0:
            amostra_q = AghAgendamentoEncerramento.query
            if empresa_id_filtro is not None:
                amostra_q = amostra_q.filter(
                    AghAgendamentoEncerramento.empresa_id == empresa_id_filtro
                )
            amostra = amostra_q.limit(3).all()
            print("  ⚠️ Nenhum registro exato encontrado. Amostra de usuario_id salvos na tabela:")
            for item_amostra in amostra:
                print(
                    f"     -> encerramento_id={item_amostra.id} | empresa_id={item_amostra.empresa_id} "
                    f"| usuario_id='{item_amostra.usuario_id}' | data_fim_real={item_amostra.data_hora_fim_real}"
                )
        print("====================================================\n")

        # --- 🎯 RECUPERAÇÃO DAS OBSERVAÇÕES / HISTÓRICO ---
        query_historico = AghAgendamentoEncerramento.query.filter(
            AghAgendamentoEncerramento.usuario_id == id_busca_obs,
            db.or_(
                AghAgendamentoEncerramento.observacoes.isnot(None),
                AghAgendamentoEncerramento.observacao.isnot(None)
            )
        )
        if empresa_id_filtro is not None:
            query_historico = query_historico.filter(
                AghAgendamentoEncerramento.empresa_id == empresa_id_filtro
            )
        historico_encerramentos = query_historico.order_by(
            AghAgendamentoEncerramento.data_hora_encerramento.desc()
        ).all()

        lista_obs_formatada = []
        for enc in historico_encerramentos:
            texto_obs = (enc.observacoes or enc.observacao or "").strip()
            if not texto_obs:
                continue

            dt_enc = enc.data_hora_encerramento or enc.data_hora_fim_real
            data_fmt = dt_enc.strftime('%d/%m/%Y às %H:%M') if dt_enc else "Data não informada"

            autor_nome = "Profissional"
            if enc.colaborador_contrato:
                autor_nome = (
                    getattr(enc.colaborador_contrato, 'nome', None)
                    or getattr(getattr(enc.colaborador_contrato, 'colaborador', None), 'nome', None)
                    or getattr(enc.colaborador_contrato, 'apelido', None)
                    or "Profissional"
                )

            lista_obs_formatada.append({
                'data': data_fmt,
                'observacao': texto_obs,
                'autor': autor_nome
            })

        # --- 🎯 CÁLCULO E DETALHAMENTO DA ÚLTIMA VISITA REGISTRADA ---
        query_visita = AghAgendamentoEncerramento.query.filter(
            AghAgendamentoEncerramento.usuario_id == id_busca_obs,
            db.or_(
                AghAgendamentoEncerramento.data_hora_fim_real.isnot(None),
                AghAgendamentoEncerramento.data_hora_encerramento.isnot(None)
            )
        )
        if empresa_id_filtro is not None:
            query_visita = query_visita.filter(
                AghAgendamentoEncerramento.empresa_id == empresa_id_filtro
            )

        if agendamento_atual_id and str(agendamento_atual_id).isdigit():
            query_visita = query_visita.filter(
                AghAgendamentoEncerramento.agendamento_id != int(agendamento_atual_id)
            )

        candidatos = query_visita.all()

        ultima_visita_enc = None
        if candidatos:
            candidatos.sort(
                key=lambda x: x.data_hora_fim_real or x.data_hora_encerramento or datetime.min,
                reverse=True
            )
            ultima_visita_enc = candidatos[0]

        ultima_visita_obj = None
        if ultima_visita_enc:
            dt_visita = ultima_visita_enc.data_hora_fim_real or ultima_visita_enc.data_hora_encerramento
            agora = datetime.now(dt_visita.tzinfo) if dt_visita and dt_visita.tzinfo else datetime.now()

            try:
                delta = agora - dt_visita
                dias = delta.days

                if dias == 0:
                    horas = delta.seconds // 3600
                    tempo_passado = "Hoje" if horas < 24 else "Há 1 dia"
                elif dias == 1:
                    tempo_passado = "Ontem"
                elif dias < 30:
                    tempo_passado = f"Há {dias} dias"
                elif dias < 365:
                    meses = dias // 30
                    tempo_passado = f"Há aproximadamente {meses} meses"
                else:
                    anos = dias // 365
                    tempo_passado = f"Há mais de {anos} anos"

                data_str = f"{dt_visita.strftime('%d/%m/%Y às %H:%M')} ({tempo_passado})"
            except Exception:
                data_str = dt_visita.strftime('%d/%m/%Y às %H:%M') if dt_visita else "Data não informada"

            prof_nome = "Profissional"
            if ultima_visita_enc.colaborador_contrato:
                prof_nome = (
                    getattr(ultima_visita_enc.colaborador_contrato, 'nome', None)
                    or getattr(getattr(ultima_visita_enc.colaborador_contrato, 'colaborador', None), 'nome', None)
                    or getattr(ultima_visita_enc.colaborador_contrato, 'apelido', None)
                    or "Profissional"
                )

            servicos_list = []
            if ultima_visita_enc.agendamento and ultima_visita_enc.agendamento.itens:
                for item in ultima_visita_enc.agendamento.itens:
                    if getattr(item, 'status_item', None) != 'cancelado':
                        servicos_list.append(item.nome_servico)

            str_servicos = ", ".join(servicos_list) if servicos_list else "Atendimento concluído"
            valor_cobrado = float(ultima_visita_enc.valor_final_cobrado or ultima_visita_enc.valor_total or 0.0)

            ultima_visita_obj = {
                'data': data_str,
                'valor_total': valor_cobrado,
                'profissionais': prof_nome,
                'servicos': str_servicos
            }

        # --- 🎯 APURAÇÃO DOS SERVIÇOS MAIS CONTRATADOS (TOP SERVIÇOS) ---
        from collections import Counter

        query_top_servicos = AghAgendamentoEncerramento.query.filter(
            AghAgendamentoEncerramento.usuario_id == id_busca_obs
        )
        if empresa_id_filtro is not None:
            query_top_servicos = query_top_servicos.filter(
                AghAgendamentoEncerramento.empresa_id == empresa_id_filtro
            )
        encerramentos_cliente = query_top_servicos.all()

        contador_servicos = Counter()
        for enc in encerramentos_cliente:
            if enc.agendamento and enc.agendamento.itens:
                for item in enc.agendamento.itens:
                    if getattr(item, 'status_item', None) != 'cancelado':
                        item_empresa_id = getattr(item, 'empresa_id', None)
                        if (
                            empresa_id_filtro is not None
                            and item_empresa_id is not None
                            and int(item_empresa_id) != empresa_id_filtro
                        ):
                            continue
                        nome_srv = item.nome_servico
                        if nome_srv:
                            contador_servicos[nome_srv] += 1

        top_servicos_lista = [
            {'nome': srv_nome, 'qtd': qtd}
            for srv_nome, qtd in contador_servicos.most_common(5)
        ]

        resposta = {
            'sucesso': True,
            'atendido': {
                'nome': getattr(atendido, 'nome', 'Cliente'),
                'foto_url': foto_url,
                'tipo_persona': tipo_persona.capitalize(),
                'is_beneficiario': is_beneficiario,
                'nome_titular_responsavel': getattr(titular, 'nome', None) if is_beneficiario else None,
                'avaliacao_interna': avaliacao_fmt,
                'telefone': telefone,
                'usa_telefone_titular': usa_telefone_titular,
                'is_aniversario_hoje': is_aniversario_hoje,
                'cliente_desde': cliente_desde_fmt,
                'nascimento_ou_ano': nascimento_fmt,
                'exibir_bloco_secundario': exibir_bloco_secundario,
                'rotulo_secundario_1': rotulo_secundario_1,
                'valor_secundario_1': valor_secundario_1,
                'rotulo_secundario_2': rotulo_secundario_2,
                'valor_secundario_2': valor_secundario_2
            },
            'top_servicos': top_servicos_lista,
            'ultima_visita': ultima_visita_obj,
            'observacoes': lista_obs_formatada
        }

        return jsonify(resposta)

    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'sucesso': False, 'mensagem': f'Erro interno no servidor: {str(e)}'}), 500


def resolver_contexto_usuario_agenda(cliente_modulo):
    """
    Identifica o nível de acesso e o estabelecimento do usuário na Agenda
    baseando-se estritamente na tabela de contratos e no papel_nivel.
    """
    uuid_cliente = str(cliente_modulo.id)

    # Busca os contratos ativos deste cliente
    contratos = ColaboradorContrato.query.filter(
        ColaboradorContrato.id_cadastro_cliente == uuid_cliente,
        ColaboradorContrato.status_profissional == 'ativo'
    ).all()

    if not contratos:
        return {'perfil': 'degustacao', 'local_id': None, 'nivel': 0}

    # Verifica se possui algum contrato com nível de Proprietário/Diretor (>= 999)
    diretorias = [c for c in contratos if c.papel_nivel >= 999]
    if diretorias:
        # Se tiver múltiplos, pega o mais recente ou o principal
        principal = diretorias[0]
        return {
            'perfil': 'proprietario',
            'local_id': principal.id_local,
            'nivel': principal.papel_nivel,
            'contrato': principal
        }

    # Caso contrário, é colaborador/operador padrão (< 999)
    operacional = contratos[0]
    return {
        'perfil': 'colaborador',
        'local_id': operacional.id_local,
        'nivel': operacional.papel_nivel,
        'contrato': operacional
    }


import os
import secrets
from flask import current_app
from PIL import Image, ImageOps

def salvar_imagem_beneficiario(foto):
    """
    Processa e otimiza exclusivamente as fotos de beneficiários (dependentes, pets, veículos),
    convertendo para WEBP com crop 1:1 e resolução 800x800 de forma isolada.
    """
    if not foto or not hasattr(foto, 'filename') or not foto.filename:
        return None

    codigo = secrets.token_hex(8)
    nome_arquivo = f"beneficiario_{codigo}.webp"

    # Pasta dedicada e isolada para beneficiários
    pasta_destino = os.path.join(
        current_app.root_path,
        'modules',
        'agenda',
        'static',
        'uploads',
        'beneficiarios'
    )
    os.makedirs(pasta_destino, exist_ok=True)

    caminho_completo = os.path.join(pasta_destino, nome_arquivo)

    try:
        img = Image.open(foto)
        img.load()

        # 1. Corrige orientação EXIF (fotos de celular)
        img = ImageOps.exif_transpose(img)

        # 2. Tratamento de transparência e conversão para RGB
        if img.mode in ('RGBA', 'LA'):
            fundo = Image.new('RGB', img.size, (255, 255, 255))
            fundo.paste(img, mask=img.getchannel('A'))
            img = fundo
        elif img.mode == 'P':
            img = img.convert('RGBA')
            fundo = Image.new('RGB', img.size, (255, 255, 255))
            fundo.paste(img, mask=img.getchannel('A'))
            img = fundo
        elif img.mode != 'RGB':
            img = img.convert('RGB')

        # 3. Crop central 1:1
        largura, altura = img.size
        if largura > altura:
            esquerda = (largura - altura) // 2
            img = img.crop((esquerda, 0, esquerda + altura, altura))
        elif altura > largura:
            topo = (altura - largura) // 2
            img = img.crop((0, topo, largura, topo + largura))

        # 4. Redimensionar para 800x800
        img = img.resize((800, 800), Image.Resampling.LANCZOS)

        # 5. Salvar em WEBP otimizado
        img.save(caminho_completo, format='WEBP', quality=85, method=6)

        return f"uploads/beneficiarios/{nome_arquivo}"

    except Exception as e:
        current_app.logger.exception(f"Erro ao processar imagem de beneficiário: {e}")
        try:
            if os.path.exists(caminho_completo):
                os.remove(caminho_completo)
        except Exception:
            pass
        return None


from datetime import datetime, time, date

@agenda_bp.route('/relatorios/dashboard-clientes', methods=['GET', 'POST'])
@login_required
def relatorio_dashboard_clientes():
    """
    Painel de Relatório Analítico e Dashboard para Clientes/Gestores.
    Lista agendamentos concluídos com filtros por período, empresa, serviço e dependentes.
    """
    usuario_core_id = current_user.id
    cliente_id_str = str(usuario_core_id)

    # 📌 1. Captura de Filtros da Requisição (Query Params / Form)
    hoje_str = datetime.now().strftime('%Y-%m-%d')
    data_inicio_str = request.values.get('data_inicio', hoje_str)
    data_fim_str = request.values.get('data_fim', hoje_str)
    empresa_id_filtro = request.values.get('empresa_id', type=int)
    servico_id_filtro = request.values.get('servico_id', type=int)
    beneficiario_id_filtro = request.values.get('beneficiario_id', 'todos')
    agrupar_por = request.values.get('agrupar_por', 'empresa')

    try:
        data_inicio = datetime.strptime(data_inicio_str, '%Y-%m-%d').date()
        data_fim = datetime.strptime(data_fim_str, '%Y-%m-%d').date()
    except ValueError:
        data_inicio = datetime.now().date()
        data_fim = datetime.now().date()

    inicio_dt = datetime.combine(data_inicio, time.min)
    fim_dt = datetime.combine(data_fim, time.max)

    # 📌 2. Construção da Query Base com LEFT JOIN em ColaboradorContrato
    query = db.session.query(
        AghAgendamentoItem,
        AghAgendamento,
        ColaboradorContrato
    ).join(
        AghAgendamento, AghAgendamentoItem.agendamento_id == AghAgendamento.id
    ).outerjoin(
        ColaboradorContrato, AghAgendamentoItem.colaborador_id_contrato == ColaboradorContrato.id
    ).filter(
        AghAgendamento.cliente_id == usuario_core_id,
        AghAgendamento.status == 'concluido',
        AghAgendamentoItem.data_hora_inicio >= inicio_dt,
        AghAgendamentoItem.data_hora_inicio <= fim_dt
    )

    # Aplicação de filtros opcionais
    if empresa_id_filtro:
        query = query.filter(AghAgendamento.empresa_id == empresa_id_filtro)

    if servico_id_filtro:
        query = query.filter(AghAgendamentoItem.servico_id == servico_id_filtro)

    if beneficiario_id_filtro == 'titular':
        query = query.filter(AghAgendamento.beneficiario_id.is_(None))
    elif beneficiario_id_filtro != 'todos':
        query = query.filter(AghAgendamento.beneficiario_id == beneficiario_id_filtro)

    resultados_brutos = query.order_by(AghAgendamentoItem.data_hora_inicio.asc()).all()

    # 📌 3. Processamento, Agrupamento e Sub-totais
    dados_agrupados = {}
    valor_total_geral = 0.0
    total_atendimentos_geral = len(resultados_brutos)

    for item, agendamento, contrato_prof in resultados_brutos:
        empresa_obj = getattr(agendamento, 'empresa', None)
        empresa_nome = empresa_obj.nome if empresa_obj else 'Empresa Geral'

        servico_nome = getattr(item, 'nome_servico', None) or (
            item.servico.nome if hasattr(item, 'servico') and item.servico else f"Serviço #{item.servico_id}")

        # Resolução do nome do profissional via contrato ou fallback seguro
        prof_nome = None

        if contrato_prof:
            prof_nome = getattr(contrato_prof, 'nome', None)

        if not prof_nome:
            id_contrato_direto = getattr(item, 'colaborador_id_contrato', None) or getattr(agendamento, 'colaborador_id_contrato', None)
            if id_contrato_direto:
                c_obj = ColaboradorContrato.query.get(id_contrato_direto)
                if c_obj:
                    prof_nome = getattr(c_obj, 'nome', None)

        if not prof_nome:
            prof_nome = (
                getattr(item, 'nome_prof_exibicao', None) or
                getattr(agendamento, 'nome_prof_exibicao', None) or
                'Especialista Responsável'
            )

        # Identificação do Beneficiário (Titular vs Dependente)
        beneficiario_obj = getattr(agendamento, 'beneficiario', None)
        nome_beneficiario = beneficiario_obj.nome if beneficiario_obj else 'Titular (Eu mesmo)'

        valor_pago = float(getattr(item, 'preco_unitario', 0.0) or getattr(item, 'valor_total', 0.0) or 0.0)
        valor_total_geral += valor_pago

        dt_inicio = item.data_hora_inicio
        dt_fim = getattr(item, 'data_hora_fim_real', None) or getattr(item, 'data_hora_fim', None)

        registro = {
            'data_formatada': dt_inicio.strftime('%d/%m/%Y') if dt_inicio else '--/--/----',
            'hora_inicio': dt_inicio.strftime('%H:%M') if dt_inicio else '--:--',
            'hora_fim': dt_fim.strftime('%H:%M') if dt_fim else '--:--',
            'servico': servico_nome,
            'empresa': empresa_nome,
            'profissional': prof_nome,
            'beneficiario': nome_beneficiario,
            'valor': valor_pago
        }

        # Chave de agrupamento dinâmica
        if agrupar_por == 'empresa':
            chave_grupo = empresa_nome
        elif agrupar_por == 'servico':
            chave_grupo = servico_nome
        else:
            chave_grupo = f"Beneficiário: {nome_beneficiario}"

        if chave_grupo not in dados_agrupados:
            dados_agrupados[chave_grupo] = {
                'itens': [],
                'subtotal_valor': 0.0,
                'subtotal_quantidade': 0
            }

        dados_agrupados[chave_grupo]['itens'].append(registro)
        dados_agrupados[chave_grupo]['subtotal_valor'] += valor_pago
        dados_agrupados[chave_grupo]['subtotal_quantidade'] += 1

    # 📌 4. Dados para o Gráfico
    labels_grafico = list(dados_agrupados.keys())
    valores_grafico = [grupo['subtotal_valor'] for grupo in dados_agrupados.values()]

    empresas_disponiveis = EseEmpresa.query.all()

    beneficiarios_usuario = ClienteBeneficiario.query.filter(
        (ClienteBeneficiario.cliente_id == cliente_id_str) |
        (ClienteBeneficiario.cliente_id == usuario_core_id),
        ClienteBeneficiario.ativo == True
    ).all()

    return render_template(
        'agenda/relatorio_dashboard.html',
        dados_agrupados=dados_agrupados,
        valor_total_geral=valor_total_geral,
        total_atendimentos_geral=total_atendimentos_geral,
        labels_grafico=labels_grafico,
        valores_grafico=valores_grafico,
        empresas=empresas_disponiveis,
        beneficiarios=beneficiarios_usuario,
        data_inicio=data_inicio_str,
        data_fim=data_fim_str,
        empresa_id_filtro=empresa_id_filtro,
        beneficiario_id_filtro=beneficiario_id_filtro,
        agrupar_por=agrupar_por
    )


@agenda_bp.route('/api/colaborador/<uuid_colab>/detalhes', methods=['GET'])
def api_detalhes_colaborador(uuid_colab):
    contrato = ColaboradorContrato.query.filter_by(id_cadastro_cliente=uuid_colab).first_or_404()

    return jsonify({
        "sucesso": True,
        "nome_exibicao": contrato.nome_exibicao_pwa_efetivo,
        "nome_real": contrato.nome,
        "cargo": contrato.cargo_formatado,
        "data_contratacao": contrato.data_contratacao_formatada,
        "quantidade_atendimentos": contrato.quantidade_total_atendimentos,
        "servico_mais_executado": contrato.servico_mais_executado,
        "biografia": getattr(contrato.detalhes_pessoais, 'biografia', 'Sem biografia cadastrada.'),
        "foto_url": contrato.url_foto_profissional
    })


@agenda_bp.route('/ajuda/cliente')
@login_required
def ajuda_cliente():
    return render_template('agenda/ajuda_cliente.html')


@agenda_bp.route('/ajuda/colaborador')
@login_required
def ajuda_colaborador():
    # Validação segura utilizando getattr para evitar AttributeError em ModCadastroCliente
    is_admin = getattr(current_user, 'is_admin', False)
    eh_colaborador = (
            is_admin or
            session.get('colaborador_ativo') or
            session.get('tem_contrato_ativo') or
            session.get('perfil') in ['admin', 'gestor', 'colaborador']
    )

    if not eh_colaborador:
        return redirect(url_for('agenda.ajuda_cliente'))

    return render_template('agenda/ajuda_colaborador.html')


def _montar_catalogo_empresas_avulso(empresas_ordenadas):
    """
    Monta o catálogo JSON-serializável de serviços (EseServicoOferecido),
    habilidades (EseColaboradorServicoHabilidade) e profissionais ativos
    (ColaboradorContrato) para cada EseEmpresa.
    """
    catalogo = {}
    if not empresas_ordenadas:
        return catalogo

    empresa_ids = [emp.id for emp in empresas_ordenadas if emp.id is not None]
    local_ids = {emp.local_id for emp in empresas_ordenadas if getattr(emp, 'local_id', None) is not None}
    ids_ref = set(empresa_ids) | local_ids

    for emp in empresas_ordenadas:
        catalogo[str(emp.id)] = {"servicos": [], "profissionais": []}

    # 1. Serviços customizados em EseServicoOferecido
    servicos_por_empresa = {emp_id: [] for emp_id in empresa_ids}
    mapa_emp_por_local = {
        emp.local_id: emp.id
        for emp in empresas_ordenadas
        if getattr(emp, 'local_id', None) is not None
    }

    servicos_query = (
        EseServicoOferecido.query.filter(
            EseServicoOferecido.empresa_id.in_(ids_ref)
        )
        .order_by(
            EseServicoOferecido.grupo.asc().nullslast(),
            EseServicoOferecido.id.asc(),
        )
        .all()
    )

    todos_servico_ids = []
    for srv in servicos_query:
        emp_destino = srv.empresa_id if srv.empresa_id in servicos_por_empresa else mapa_emp_por_local.get(srv.empresa_id)
        if emp_destino is None:
            continue

        todos_servico_ids.append(srv.id)
        servicos_por_empresa[emp_destino].append(
            {
                "id": srv.id,
                "nome": srv.nome,
                "duracao_minutos": int(srv.duracao_em_minutos or 30),
                "preco": float(srv.preco or 0.0),
                "servicos_ids_habilitados": [],
            }
        )

    # 2. Profissionais ativos em ColaboradorContrato
    contratos_por_empresa = {emp_id: [] for emp_id in empresa_ids}
    todos_contrato_ids = []

    contratos = (
        ColaboradorContrato.query.filter(
            ColaboradorContrato.id_local.in_(ids_ref),
            ColaboradorContrato.status_profissional == 'ativo',
            ColaboradorContrato.data_desligamento.is_(None),
        )
        .all()
    )

    for c in contratos:
        emp_destino = c.id_local if c.id_local in contratos_por_empresa else mapa_emp_por_local.get(c.id_local)
        if emp_destino is None:
            continue

        todos_contrato_ids.append(c.id)
        nome_prof = (
            getattr(c, "nome_exibicao_pwa_efetivo", None)
            or getattr(c, "nome", None)
            or f"Profissional #{c.id}"
        )
        contratos_por_empresa[emp_destino].append(
            {
                "id": str(c.id),
                "contrato_id_int": c.id,
                "nome": nome_prof,
                "cargo": getattr(c, "cargo_formatado", None) or "Especialista",
                "servicos_ids": [],
            }
        )

    # 3. Matriz N:N de habilidades em EseColaboradorServicoHabilidade
    habilidades_por_contrato = {}
    habilidades_por_servico = {}
    if todos_contrato_ids and todos_servico_ids:
        habilidades = EseColaboradorServicoHabilidade.query.filter(
            EseColaboradorServicoHabilidade.contrato_id.in_(todos_contrato_ids),
            EseColaboradorServicoHabilidade.servico_oferecido_id.in_(todos_servico_ids),
        ).all()

        for hab in habilidades:
            habilidades_por_contrato.setdefault(hab.contrato_id, set()).add(hab.servico_oferecido_id)
            habilidades_por_servico.setdefault(hab.servico_oferecido_id, set()).add(str(hab.contrato_id))

    # 4. Consolida serviços e profissionais por empresa.id
    for emp in empresas_ordenadas:
        emp_key = str(emp.id)
        servs_emp = servicos_por_empresa.get(emp.id, [])
        profs_emp = contratos_por_empresa.get(emp.id, [])

        # Deduplica serviços por id
        vistos_srv = set()
        servs_final = []
        for s in servs_emp:
            if s["id"] in vistos_srv:
                continue
            vistos_srv.add(s["id"])
            s["profissionais_ids"] = sorted(habilidades_por_servico.get(s["id"], set()))
            servs_final.append(s)

        # Deduplica profissionais por id
        vistos_prof = set()
        profs_final = []
        for p in profs_emp:
            if p["id"] in vistos_prof:
                continue
            vistos_prof.add(p["id"])
            p["servicos_ids"] = sorted(habilidades_por_contrato.get(p["contrato_id_int"], set()))
            profs_final.append(
                {
                    "id": p["id"],
                    "nome": p["nome"],
                    "cargo": p["cargo"],
                    "servicos_ids": p["servicos_ids"],
                }
            )

        catalogo[emp_key] = {
            "servicos": servs_final,
            "profissionais": profs_final,
        }

    return catalogo


@agenda_bp.route('/avulso', methods=['GET'])
def pagina_agendamento_avulso():
    empresas_ordenadas = _listar_empresas_agenda_ordenadas()
    catalogo_empresas_avulso = _montar_catalogo_empresas_avulso(empresas_ordenadas)

    cpf_param = limpar_mascara(request.args.get('cpf')) or ''
    dados_solicitante = None

    if len(cpf_param) == 11:
        cpf_hash = IdentidadeCivil.gerar_hash(cpf_param)
        registro_fila = (
            ModFilaAtivacaoCliente.query
            .filter(ModFilaAtivacaoCliente.cpf_hash == cpf_hash)
            .order_by(ModFilaAtivacaoCliente.id.desc())
            .first()
        )
        dados_solicitante = {
            'cpf': cpf_param,
            'nome': (registro_fila.nome or '').strip() if registro_fila else None,
            'whatsapp': limpar_mascara(registro_fila.whatsapp) if (registro_fila and registro_fila.whatsapp) else None,
            'email': (registro_fila.email or '').strip().lower() if (registro_fila and registro_fila.email) else None,
        }

    return render_template(
        'agenda/agendamento_avulso.html',
        empresas=empresas_ordenadas,
        catalogo_empresas_avulso=catalogo_empresas_avulso,
        concluido=False,
        agendamento=None,
        total_avulsos=0,
        dados_solicitante=dados_solicitante,
        link_ativacao=None,
    )

@agenda_bp.route('/avulso/agendar', methods=['POST'])
def criar_agendamento_avulso():
    cpf_digitos = limpar_mascara(request.form.get('cpf')) or ''
    cpf_hash = IdentidadeCivil.gerar_hash(cpf_digitos) if len(cpf_digitos) == 11 else ''

    empresa_id = request.form.get('empresa_id', type=int)
    prof_selecionado_raw = (request.form.get('id_profissional') or '').strip()
    data_hora_str = (request.form.get('data_hora_atendimento') or '').strip()
    preco_form = request.form.get('preco_cobrado', type=float)
    acao_existente = (request.form.get('acao_agendamento_existente') or '').strip().lower()

    if not cpf_hash or not empresa_id or not data_hora_str:
        flash("Informe um CPF válido, a empresa e a data/hora do atendimento.", "warning")
        return redirect(url_for('agenda.pagina_agendamento_avulso'))

    empresa_ese = (
        EseEmpresa.query.join(
            ModEmpresaModulo,
            ModEmpresaModulo.empresa_id == EseEmpresa.id,
        )
        .filter(
            EseEmpresa.id == empresa_id,
            ModEmpresaModulo.modulo_slug == 'agenda',
            ModEmpresaModulo.ativo.is_(True),
            ModEmpresaModulo.status_homologacao.notin_(['bloqueado', 'cancelado']),
        )
        .first()
    )
    if not empresa_ese:
        flash("Empresa selecionada não encontrada ou sem acesso ao módulo Agenda.", "warning")
        return redirect(url_for('agenda.pagina_agendamento_avulso'))

    id_ref_local = empresa_ese.local_id or empresa_ese.id
    ids_empresa_validos = {int(empresa_id), int(id_ref_local)}

    # 1. Se já possui vínculo ativo no módulo Agenda, grava o cookie e direciona para a entrada padrão
    if verificar_vinculo_modulo_ativo(cpf_hash, 'agenda'):
        flash("Seu CPF já possui vínculo ativo com o módulo Agenda.", "info")
        resp = make_response(redirect(url_for('agenda.index_agenda')))
        return aplicar_cookie_agenda_habilitado(resp)

    # 2. Histórico do cpf_hash na fila de ativação (prioriza registro vinculado à empresa selecionada)
    registro_fila = (
        ModFilaAtivacaoCliente.query
        .filter(ModFilaAtivacaoCliente.cpf_hash == cpf_hash)
        .order_by(ModFilaAtivacaoCliente.id.desc())
        .first()
    )

    nome_cli = (request.form.get('nome') or (registro_fila.nome if registro_fila else '') or '').strip()
    whatsapp_cli = limpar_mascara(request.form.get('whatsapp') or (registro_fila.whatsapp if registro_fila else '') or '') or ''
    email_cli = ((request.form.get('email') or (registro_fila.email if registro_fila else '') or '').strip().lower() or None)

    if not nome_cli or not whatsapp_cli:
        flash("Preencha nome completo e WhatsApp para concluir o agendamento.", "warning")
        return redirect(url_for('agenda.pagina_agendamento_avulso'))

    ag_aberto_obj = None
    if registro_fila and registro_fila.agendamento_id:
        ag_cand = db.session.get(AghAgendamento, registro_fila.agendamento_id)
        if (
            ag_cand
            and int(ag_cand.empresa_id) in ids_empresa_validos
            and (ag_cand.status or '').lower() in {'confirmado', 'pendente', 'agendado', 'aguardando'}
        ):
            ag_aberto_obj = ag_cand

    if ag_aberto_obj and acao_existente not in {'reagendar', 'novo'}:
        servicos_atuais_ids = [
            it.servico_id for it in (ag_aberto_obj.itens or []) if getattr(it, 'servico_id', None) is not None
        ]
        prof_atual_id = ''
        if ag_aberto_obj.itens:
            prof_atual_id = str(getattr(ag_aberto_obj.itens[0], 'colaborador_id_contrato', '') or '').strip()

        empresas_ordenadas = _listar_empresas_agenda_ordenadas()
        catalogo_empresas_avulso = _montar_catalogo_empresas_avulso(empresas_ordenadas)
        return render_template(
            'agenda/agendamento_avulso.html',
            empresas=empresas_ordenadas,
            catalogo_empresas_avulso=catalogo_empresas_avulso,
            concluido=False,
            agendamento=None,
            total_avulsos=0,
            dados_solicitante={
                'cpf': cpf_digitos,
                'nome': nome_cli,
                'whatsapp': whatsapp_cli,
                'email': email_cli,
            },
            agendamento_aberto={
                'fila_id': registro_fila.id,
                'agendamento_id': ag_aberto_obj.id,
                'empresa_id': empresa_id,
                'data_iso': ag_aberto_obj.data_hora_inicio.strftime('%Y-%m-%d') if ag_aberto_obj.data_hora_inicio else '',
                'hora_str': ag_aberto_obj.data_hora_inicio.strftime('%H:%M') if ag_aberto_obj.data_hora_inicio else '',
                'data_hora': ag_aberto_obj.data_hora_inicio.strftime('%d/%m/%Y às %H:%M') if ag_aberto_obj.data_hora_inicio else '',
                'servico_ids': servicos_atuais_ids,
                'profissional_id': prof_atual_id,
                'status': ag_aberto_obj.status,
            },
            link_ativacao=None,
        )

    try:
        data_inicio = datetime.strptime(data_hora_str, "%Y-%m-%d %H:%M")
    except ValueError:
        flash("Formato de data e hora inválido. Use AAAA-MM-DD HH:MM.", "danger")
        return redirect(url_for('agenda.pagina_agendamento_avulso'))

    agora_local = datetime.now(ZoneInfo('America/Sao_Paulo')).replace(tzinfo=None)
    if data_inicio.date() == agora_local.date() and data_inicio < agora_local:
        flash("Não é permitido agendar em um horário que já passou no dia de hoje.", "danger")
        return redirect(url_for('agenda.pagina_agendamento_avulso'))

    fechado, _ = _verificar_fechamento_data_balcao(id_ref_local, data_inicio.date())
    if fechado:
        flash("A data selecionada não está disponível para agendamento.", "warning")
        return redirect(url_for('agenda.pagina_agendamento_avulso'))

    raw_servicos = request.form.getlist('id_servico[]') or request.form.getlist('id_servico')
    servico_ids = []
    for item in raw_servicos:
        if isinstance(item, str) and ',' in item:
            servico_ids.extend([int(x.strip()) for x in item.split(',') if x.strip().isdigit()])
        elif str(item).isdigit():
            servico_ids.append(int(item))

    contrato_preferencial = None
    if prof_selecionado_raw:
        contratos_empresa = ColaboradorContrato.query.filter(
            ColaboradorContrato.id_local == id_ref_local,
            ColaboradorContrato.status_profissional == 'ativo',
            ColaboradorContrato.data_desligamento.is_(None),
        ).all()
        alvo = prof_selecionado_raw.lower()
        for c in contratos_empresa:
            if alvo in {
                str(c.id or '').strip().lower(),
                str(c.id_cadastro_cliente or '').strip().lower(),
                str(c.id_usuario or '').strip().lower(),
            }:
                contrato_preferencial = c
                break

    servicos_sel, duracao_calculada, preco_composicao = _calcular_composicao_servicos_balcao(
        empresa_id=id_ref_local,
        servico_ids=servico_ids,
        valor_fallback=preco_form,
    )
    duracao_fallback = request.form.get('duracao_servico', type=int) or duracao_calculada or 60
    preco_fallback = preco_form if (preco_form is not None and preco_form > 0) else preco_composicao

    itens_planejados, data_hora_fim_total, preco_total = _montar_plano_atendimento_balcao(
        empresa_id=id_ref_local,
        data_inicio=data_inicio,
        servicos_sel=servicos_sel,
        duracao_fallback=duracao_fallback,
        preco_fallback=preco_fallback,
        contrato_preferencial=contrato_preferencial,
    )

    if not itens_planejados or any(item['contrato_id'] is None for item in itens_planejados):
        flash("Não há profissional disponível para este horário.", "danger")
        return redirect(url_for('agenda.pagina_agendamento_avulso'))

    itens_pendentes = [item for item in itens_planejados if item['status_item'] != 'confirmado']
    if itens_pendentes and len(itens_planejados) > 1:
        flash("Não foi possível confirmar a sequência de serviços neste horário.", "danger")
        return redirect(url_for('agenda.pagina_agendamento_avulso'))
    for item in itens_pendentes:
        item['status_item'] = 'confirmado'

    preco_cobrado_final = preco_total if preco_total > 0 else float(preco_form or 0.0)

    try:
        eh_reagendamento_direto = bool(ag_aberto_obj and acao_existente == 'reagendar')
        agora_utc = datetime.now(timezone.utc)

        if eh_reagendamento_direto:
            ag_alvo = ag_aberto_obj
            ag_alvo.empresa_id = id_ref_local
            ag_alvo.valor_total = preco_cobrado_final
            ag_alvo.data_hora_inicio = data_inicio
            ag_alvo.data_hora_fim = data_hora_fim_total
            ag_alvo.status = 'confirmado'

            AghAgendamentoItem.query.filter_by(agendamento_id=ag_alvo.id).delete()
            for item in itens_planejados:
                novo_item = AghAgendamentoItem(
                    agendamento_id=ag_alvo.id,
                    servico_id=item['servico_id'],
                    colaborador_id_contrato=str(item['contrato_id']),
                    ordem_execucao=item['ordem_execucao'],
                    duracao_minutos=int(item['duracao_minutos']),
                    data_hora_inicio=item['inicio'],
                    data_hora_fim=item['fim'],
                    preco_unitario=item['preco_unitario'],
                    status_item=item['status_item'],
                )
                db.session.add(novo_item)

            registro_fila.nome = nome_cli
            registro_fila.whatsapp = whatsapp_cli
            if email_cli:
                registro_fila.email = email_cli
            registro_fila.agendamento_id = ag_alvo.id
            registro_fila.ultimo_agendamento_avulso_em = agora_utc
            registro_fila.data_disparo = agora_utc
            registro_fila.data_expiracao = agora_utc + timedelta(hours=24)
            total_avulsos = int(registro_fila.qtd_agendamentos_avulsos or 1)
            agendamento_resultado = ag_alvo
        else:
            novo_agendamento = AghAgendamento(
                empresa_id=id_ref_local,
                cliente_id=None,
                beneficiario_id=None,
                valor_total=preco_cobrado_final,
                data_hora_inicio=data_inicio,
                data_hora_fim=data_hora_fim_total,
                status='confirmado',
                tipo_origem='avulso',
            )
            db.session.add(novo_agendamento)
            db.session.flush()

            for item in itens_planejados:
                novo_item = AghAgendamentoItem(
                    agendamento_id=novo_agendamento.id,
                    servico_id=item['servico_id'],
                    colaborador_id_contrato=str(item['contrato_id']),
                    ordem_execucao=item['ordem_execucao'],
                    duracao_minutos=int(item['duracao_minutos']),
                    data_hora_inicio=item['inicio'],
                    data_hora_fim=item['fim'],
                    preco_unitario=item['preco_unitario'],
                    status_item=item['status_item'],
                )
                db.session.add(novo_item)

            qtd_anterior = int(registro_fila.qtd_agendamentos_avulsos or 0) if registro_fila else 0
            total_avulsos = qtd_anterior + 1
            novo_fila = ModFilaAtivacaoCliente(
                cpf_hash=cpf_hash,
                agendamento_id=novo_agendamento.id,
                nome=nome_cli,
                whatsapp=whatsapp_cli,
                email=email_cli,
                qtd_agendamentos_avulsos=total_avulsos,
                ultimo_agendamento_avulso_em=agora_utc,
                data_disparo=agora_utc,
                data_expiracao=agora_utc + timedelta(hours=24),
                data_tentativa_abertura=None,
            )
            db.session.add(novo_fila)
            agendamento_resultado = novo_agendamento

        db.session.commit()
    except Exception:
        db.session.rollback()
        flash("Não foi possível salvar o agendamento avulso. Tente novamente.", "danger")
        return redirect(url_for('agenda.pagina_agendamento_avulso'))

    dados_solicitante = {
        'nome': nome_cli,
        'whatsapp': whatsapp_cli,
        'email': email_cli,
    }

    link_ativacao = url_for('agenda.index_agenda')
    empresas_ordenadas = _listar_empresas_agenda_ordenadas()
    catalogo_empresas_avulso = _montar_catalogo_empresas_avulso(empresas_ordenadas)

    return render_template(
        'agenda/agendamento_avulso.html',
        empresas=empresas_ordenadas,
        catalogo_empresas_avulso=catalogo_empresas_avulso,
        concluido=True,
        agendamento=agendamento_resultado,
        total_avulsos=total_avulsos,
        dados_solicitante=dados_solicitante,
        link_ativacao=link_ativacao,
    )

from sqlalchemy import text

def _consolidar_interesses_cliente(cliente_uuid: str, taxonomia_ids: list[int], origem: str = "agendamento") -> None:
    """Insere interesses em mod_cliente_interesses evitando duplicidade por (mod_cliente_id, taxonomia_id)."""
    if not cliente_uuid or not taxonomia_ids:
        return

    ids_unicos = sorted({int(t_id) for t_id in taxonomia_ids if t_id is not None})
    for tax_id in ids_unicos:
        existe = db.session.execute(
            text(
                """
                SELECT 1
                FROM mod_cliente_interesses
                WHERE mod_cliente_id = :cli_id AND taxonomia_id = :tax_id
                LIMIT 1
                """
            ),
            {"cli_id": cliente_uuid, "tax_id": tax_id},
        ).fetchone()

        if not existe:
            db.session.execute(
                text(
                    """
                    INSERT INTO mod_cliente_interesses (mod_cliente_id, taxonomia_id, origem_consumo, criado_em)
                    VALUES (:cli_id, :tax_id, :origem, :criado_em)
                    """
                ),
                {
                    "cli_id": cliente_uuid,
                    "tax_id": tax_id,
                    "origem": origem,
                    "criado_em": datetime.now(timezone.utc),
                },
            )


import re
import uuid
from datetime import datetime, timezone
from flask import current_app, flash, redirect, render_template, request, url_for
from werkzeug.security import generate_password_hash


def _gerar_username_modulo_unico(base_nome: str, cpf_hash: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "", (base_nome or "cli").lower())[:12] or "cli"
    sufixo = (cpf_hash or uuid.uuid4().hex)[:8]
    candidato = f"{slug}_{sufixo}"[:50]
    contador = 1
    atual = candidato
    while ModCadastroCliente.query.filter_by(username_modulo=atual).first() is not None:
        atual = f"{candidato[:44]}_{contador}"
        contador += 1
    return atual


@agenda_bp.route('/avulso/ativar/<int:fila_id>', methods=['GET', 'POST'])
def ativar_conta_avulsa(fila_id: int):
    registro_fila = db.session.get(ModFilaAtivacaoCliente, fila_id)
    if not registro_fila:
        flash("Link de ativação não encontrado ou já processado.", "warning")
        return redirect(url_for('agenda.pagina_agendamento_avulso'))

    agora_utc = datetime.now(timezone.utc)
    if registro_fila.data_tentativa_abertura is None:
        registro_fila.data_tentativa_abertura = agora_utc

    if request.method == 'GET':
        db.session.commit()
        return render_template(
            'agenda/ativar_conta_avulsa.html',
            fila=registro_fila,
        )

    cpf_digitos = re.sub(r'\D', '', request.form.get('cpf') or '')
    if len(cpf_digitos) != 11:
        flash("Informe um CPF válido com 11 dígitos.", "warning")
        return render_template('agenda/ativar_conta_avulsa.html', fila=registro_fila)

    cpf_hash = IdentidadeCivil.gerar_hash(cpf_digitos)
    if registro_fila.cpf_hash and registro_fila.cpf_hash != cpf_hash:
        flash("O CPF informado não corresponde a este link de ativação.", "danger")
        return render_template('agenda/ativar_conta_avulsa.html', fila=registro_fila)

    nome_oficial = (request.form.get('nome') or registro_fila.nome or '').strip()
    whatsapp_oficial = re.sub(r'\D', '', request.form.get('whatsapp') or registro_fila.whatsapp or '')
    email_oficial = ((request.form.get('email') or registro_fila.email or '').strip().lower())
    senha_raw = (request.form.get('senha') or '').strip()

    if not nome_oficial or not email_oficial:
        flash("Nome completo e e-mail são obrigatórios para ativar sua conta no módulo Agenda.", "warning")
        return render_template('agenda/ativar_conta_avulsa.html', fila=registro_fila)

    cliente_mod = ModCadastroCliente.query.filter_by(cpf_hash=cpf_hash).first()
    if not cliente_mod:
        cliente_mod = ModCadastroCliente.query.filter_by(email=email_oficial).first()

    if not cliente_mod:
        if not senha_raw:
            flash("Defina uma senha para concluir a ativação do seu acesso.", "warning")
            return render_template('agenda/ativar_conta_avulsa.html', fila=registro_fila)

        identidade = IdentidadeCivil.query.filter_by(cpf_hash=cpf_hash).first()
        usuario_core = identidade.usuario if (identidade and identidade.usuario) else None

        cliente_mod = ModCadastroCliente(
            id=str(uuid.uuid4()),
            usuario_id=usuario_core.id if usuario_core else None,
            nome=nome_oficial,
            email=email_oficial,
            whatsapp=whatsapp_oficial,
            username_modulo=_gerar_username_modulo_unico(nome_oficial, cpf_hash),
            senha_hash=generate_password_hash(senha_raw),
            status_conta='ativo',
        )
        cliente_mod.cpf = cpf_digitos
        db.session.add(cliente_mod)
        db.session.flush()
    else:
        cliente_mod.nome = nome_oficial
        cliente_mod.whatsapp = whatsapp_oficial
        if not cliente_mod.email:
            cliente_mod.email = email_oficial
        if not cliente_mod.cpf_encrypted or cliente_mod.cpf_hash != cpf_hash:
            cliente_mod.cpf = cpf_digitos
        if senha_raw:
            cliente_mod.senha_hash = generate_password_hash(senha_raw)
        cliente_mod.status_conta = 'ativo'

    cliente_uuid = str(cliente_mod.id)

    # 1. Garante vínculo ativo do módulo Agenda na ModVinculoModulo
    vinculo = verificar_vinculo_modulo_ativo(cpf_hash, 'agenda')
    if not vinculo:
        vinculo_existente = (
            ModVinculoModulo.query.filter(
                ModVinculoModulo.cpf_hash == cpf_hash,
                ModVinculoModulo.modulo_slug == 'agenda',
            )
            .order_by(ModVinculoModulo.id.desc())
            .first()
        )
        if vinculo_existente:
            vinculo_existente.ativo = True
            if not vinculo_existente.email_customizado:
                vinculo_existente.email_customizado = email_oficial
        else:
            db.session.add(
                ModVinculoModulo(
                    cpf_hash=cpf_hash,
                    modulo_slug='agenda',
                    local_id=None,
                    email_customizado=email_oficial,
                    ativo=True,
                )
            )

    # 2. Associa o agendamento avulso da fila ao perfil char(36)
    if registro_fila.agendamento_id:
        ag = db.session.get(AghAgendamento, registro_fila.agendamento_id)
        if ag and ag.cliente_id is None:
            ag.cliente_id = cliente_uuid

    # 3. Consolida interesses em mod_cliente_interesses sem duplicar
    taxonomia_ids = [
        int(t) for t in (request.form.getlist('taxonomia_id') or request.form.getlist('taxonomia_id[]'))
        if str(t).isdigit()
    ]
    _consolidar_interesses_cliente(cliente_uuid=cliente_uuid, taxonomia_ids=taxonomia_ids, origem='agendamento')

    # 4. Retira o registro da fila de trânsito
    db.session.delete(registro_fila)
    db.session.commit()

    flash("Conta ativada com sucesso! Agora você já utiliza o módulo Agenda completo.", "success")
    return redirect(url_for('agenda.dashboard_cliente'))

def _listar_empresas_agenda_ordenadas():
    return (
        EseEmpresa.query.join(
            ModEmpresaModulo,
            ModEmpresaModulo.empresa_id == EseEmpresa.id,
        )
        .filter(
            ModEmpresaModulo.modulo_slug == 'agenda',
            ModEmpresaModulo.ativo.is_(True),
            ModEmpresaModulo.status_homologacao.notin_(['bloqueado', 'cancelado']),
        )
        .order_by(EseEmpresa.nome.asc())
        .all()
    )


@agenda_bp.route('/avulso/verificar-cpf', methods=['GET'])
def verificar_cpf_avulso():
    cpf_limpo = limpar_mascara(request.args.get('cpf')) or ''
    if len(cpf_limpo) != 11:
        return jsonify({
            'sucesso': True,
            'vinculado_agenda': False,
            'dados_solicitante': None,
            'agendamento_aberto': None,
        }), 200

    cpf_hash = IdentidadeCivil.gerar_hash(cpf_limpo)
    if verificar_vinculo_modulo_ativo(cpf_hash, 'agenda'):
        resp = make_response(
            jsonify({
                'sucesso': True,
                'vinculado_agenda': True,
                'redirect_url': url_for('agenda.index_agenda'),
            }),
            200,
        )
        return aplicar_cookie_agenda_habilitado(resp)

    registro_fila = (
        ModFilaAtivacaoCliente.query
        .filter(ModFilaAtivacaoCliente.cpf_hash == cpf_hash)
        .order_by(ModFilaAtivacaoCliente.id.desc())
        .first()
    )

    dados_solicitante = None
    agendamento_aberto = None

    if registro_fila:
        dados_solicitante = {
            'nome': (registro_fila.nome or '').strip() or None,
            'whatsapp': limpar_mascara(registro_fila.whatsapp) or None,
            'email': (registro_fila.email or '').strip().lower() or None,
        }

        if registro_fila.agendamento_id:
            ag_existente = db.session.get(AghAgendamento, registro_fila.agendamento_id)
            if ag_existente and (ag_existente.status or '').lower() in {'confirmado', 'pendente', 'agendado'}:
                agendamento_aberto = {
                    'fila_id': registro_fila.id,
                    'agendamento_id': ag_existente.id,
                    'data_hora': ag_existente.data_hora_inicio.strftime('%d/%m/%Y às %H:%M') if ag_existente.data_hora_inicio else '',
                    'status': ag_existente.status,
                }

    return jsonify({
        'sucesso': True,
        'vinculado_agenda': False,
        'dados_solicitante': dados_solicitante,
        'agendamento_aberto': agendamento_aberto,
    }), 200

COOKIE_AGENDA_HABILITADO = 'feedin_agenda_habilitado'


def aplicar_cookie_agenda_habilitado(response, max_age_dias=365):
    """Marca o navegador como reconhecido para acesso direto ao auth da Agenda."""
    response.set_cookie(
        COOKIE_AGENDA_HABILITADO,
        '1',
        max_age=max_age_dias * 24 * 60 * 60,
        httponly=True,
        samesite='Lax',
        secure=not current_app.debug,
        path='/',
    )
    return response


def usuario_tem_cookie_agenda():
    return request.cookies.get(COOKIE_AGENDA_HABILITADO) == '1'

@agenda_bp.route('/empresa/<int:empresa_id>/minhas-ausencias', methods=['GET', 'POST'], endpoint='minhas_ausencias')
@login_required
@requer_modulo('agenda')
def minhas_ausencias(empresa_id):
    empresa = EseEmpresa.query.get_or_404(empresa_id)
    usuario_uuid = str(getattr(current_user, 'id', getattr(current_user, 'uuid', ''))).strip().lower()

    from feedin.modules.empresa.sub_rotas.horarios_e_regras import processar_gravacao_excecao

    contrato = ColaboradorContrato.query.filter(
        ColaboradorContrato.id_local == empresa_id,
        ColaboradorContrato.id_cadastro_cliente == usuario_uuid,
        ColaboradorContrato.status_profissional == 'ativo'
    ).first()

    if not contrato:
        flash("Você não possui vínculo ativo de colaborador nesta empresa.", "warning")
        return redirect(url_for('agenda.dashboard_empresa', empresa_id=empresa_id))

    if request.method == 'POST':
        try:
            # Se o próprio gestor estiver usando a tela dele, aprova automático; colaborador entra pendente (ativo=False)
            eh_gestor = (getattr(contrato, 'papel_nivel', 0) or 0) >= 600 or bool(getattr(current_user, 'is_admin', False))

            processar_gravacao_excecao(
                empresa_id=empresa.id,
                contrato_id=contrato.id,
                form_data=request.form,
                aprovacao_automatica=eh_gestor
            )

            if eh_gestor:
                flash("Bloqueio registrado e ativado na sua grade!", "success")
            else:
                flash("Solicitação enviada! Ela ficará visível na sua grade assim que o gestor aprovar.", "info")

            return redirect(url_for('agenda.minhas_ausencias', empresa_id=empresa_id))
        except Exception as e:
            db.session.rollback()
            flash(f"Não foi possível registrar a solicitação: {str(e)}", "danger")

    hoje = datetime.now(ZoneInfo('America/Sao_Paulo')).date()

    pendentes = EseExcecaoCalendario.query.filter_by(
        empresa_id=str(empresa.id),
        contrato_id=str(contrato.id),
        ativo=False
    ).order_by(EseExcecaoCalendario.data_inicio.asc()).all()

    aprovadas_futuras = EseExcecaoCalendario.query.filter(
        EseExcecaoCalendario.empresa_id == str(empresa.id),
        EseExcecaoCalendario.contrato_id == str(contrato.id),
        EseExcecaoCalendario.ativo == True,
        EseExcecaoCalendario.data_fim >= hoje
    ).order_by(EseExcecaoCalendario.data_inicio.asc()).all()

    historico_passado = EseExcecaoCalendario.query.filter(
        EseExcecaoCalendario.empresa_id == str(empresa.id),
        EseExcecaoCalendario.contrato_id == str(contrato.id),
        EseExcecaoCalendario.ativo == True,
        EseExcecaoCalendario.data_fim < hoje
    ).order_by(EseExcecaoCalendario.data_inicio.desc()).limit(15).all()

    return render_template(
        'agenda/minhas_ausencias.html',
        empresa=empresa,
        contrato=contrato,
        pendentes=pendentes,
        aprovadas_futuras=aprovadas_futuras,
        historico_passado=historico_passado,
        hoje=hoje
    )


@agenda_bp.route('/empresa/<int:empresa_id>/minhas-ausencias/<string:excecao_id>/cancelar', methods=['POST'], endpoint='cancelar_minha_ausencia')
@login_required
@requer_modulo('agenda')
def cancelar_minha_ausencia(empresa_id, excecao_id):
    usuario_uuid = str(getattr(current_user, 'id', getattr(current_user, 'uuid', ''))).strip().lower()
    contrato = ColaboradorContrato.query.filter(
        ColaboradorContrato.id_local == empresa_id,
        ColaboradorContrato.id_cadastro_cliente == usuario_uuid,
        ColaboradorContrato.status_profissional == 'ativo'
    ).first_or_404()

    excecao = EseExcecaoCalendario.query.filter_by(
        id=excecao_id,
        empresa_id=str(empresa_id),
        contrato_id=str(contrato.id),
        ativo=False  # Colaborador só pode cancelar por aqui enquanto ainda estiver pendente
    ).first_or_404()

    db.session.delete(excecao)
    db.session.commit()
    flash("Solicitação pendente cancelada.", "success")
    return redirect(url_for('agenda.minhas_ausencias', empresa_id=empresa_id))


@agenda_bp.route('/agendamento/<int:agendamento_id>/aceitar-substituto', methods=['GET', 'POST'], endpoint='aceitar_substituto')
def aceitar_substituto(agendamento_id):
    """
    Permite ao cliente confirmar a troca de profissional mantendo data e horário originais.
    """
    agendamento = AghAgendamento.query.get_or_404(agendamento_id)
    novo_contrato_id = request.args.get('novo_contrato', type=int) or request.form.get('novo_contrato', type=int)

    if agendamento.status != 'aguardando_confirmacao_cliente' or not novo_contrato_id:
        flash("Esta solicitação de troca já foi processada ou expirou.", "info")
        return redirect(url_for('agenda.dashboard_cliente'))

    novo_profissional = ColaboradorContrato.query.filter_by(
        id=novo_contrato_id,
        id_local=agendamento.empresa_id,
        status_profissional='ativo'
    ).first_or_404()

    # Revalida disponibilidade no momento do clique para evitar dupla reserva
    slots = calcular_slots_disponiveis_colaborador(
        empresa_id=agendamento.empresa_id,
        contrato_id=novo_profissional.id,
        data_alvo=agendamento.data_hora_inicio.date()
    )
    if agendamento.data_hora_inicio.strftime("%H:%M") not in slots:
        flash(
            f"O horário das {agendamento.data_hora_inicio.strftime('%H:%M')} com {novo_profissional.nome} "
            "não está mais disponível. Escolha um novo horário abaixo.",
            "warning"
        )
        return redirect(url_for('agenda.reagendar_cliente', agendamento_id=agendamento.id))

    # Efetiva a troca no agendamento e nos itens vinculados ao profissional ausente
    agendamento.profissional_id = novo_profissional.id
    for item in (agendamento.itens or []):
        item.colaborador_id_contrato = str(novo_profissional.id)

    agendamento.status = 'confirmado'
    db.session.commit()

    flash(f"Agendamento confirmado com {novo_profissional.nome} para {agendamento.data_hora_inicio.strftime('%d/%m às %H:%M')}!", "success")
    return redirect(url_for('agenda.dashboard_cliente'))


@agenda_bp.route('/agendamento/<int:agendamento_id>/reagendar', methods=['GET'], endpoint='reagendar_cliente')
@login_required
def reagendar_cliente(agendamento_id):
    """
    Ponto de entrada para links de notificação/WhatsApp de reagendamento.
    Redireciona para o dashboard do cliente acionando automaticamente o modal dinâmico.
    """
    agendamento = AghAgendamento.query.get_or_404(agendamento_id)

    # Segurança: garante que o agendamento pertence ao usuário logado
    usuario_uuid = str(getattr(current_user, 'id', getattr(current_user, 'uuid', ''))).strip().lower()
    cliente_ag = getattr(agendamento, 'cliente', None)
    cliente_uid = str(getattr(cliente_ag, 'usuario_id', '') or getattr(agendamento, 'cliente_id', '')).strip().lower()

    if cliente_uid and usuario_uuid and cliente_uid != usuario_uuid:
        flash("Você não tem permissão para alterar este agendamento.", "warning")
        return redirect(url_for('agenda.dashboard_cliente'))

    return redirect(url_for('agenda.dashboard_cliente', abrir_reagendamento=agendamento.id))
import os
import re
import io
import csv
import json
import uuid
import base64
import random
import secrets
from itertools import groupby
from io import TextIOWrapper
from datetime import datetime, timezone, date, timedelta
from zoneinfo import ZoneInfo
from urllib.parse import quote
from functools import wraps
from flask_mail import Message

# 1. BIBLIOTECAS EXTERNAS ESPECÍFICAS
import pytz
import qrcode
import markdown
import requests
import webauthn
from PIL import Image, ImageOps
from cryptography.fernet import Fernet
from markupsafe import escape, Markup

# 2. METODOLOGIAS DO FLASK, SEGURANÇA E EXTENSÕES
from flask import (
    url_for, redirect, render_template, flash, session, request,
    abort, Response, jsonify, current_app, send_from_directory,
    Blueprint, send_file, make_response, Flask
)
from flask_login import login_required, login_user, logout_user, current_user
from flask_wtf import FlaskForm
from flask_wtf.csrf import validate_csrf, CSRFProtect
from flask_bcrypt import check_password_hash, generate_password_hash
from itsdangerous import URLSafeTimedSerializer, SignatureExpired, BadSignature
from werkzeug.routing.exceptions import BuildError

# 3. CONEXÃO COM O MOTOR DO CORE (Vem de feedin)
from feedin import database, bcrypt, csrf, mail  # Objetos centrais criados na Factory

# 4. FORMULÁRIOS DO CORE (WTFORMS)
from feedin.forms import (
    FormLogin, FormNewUser, FormPerfil, FormApelido, FormConvite,
    FormConexao, FormEsqueceuSenha, FormResetarSenha
)

# 5. WEBAUTHN (AUTENTICAÇÃO BIOMÉTRICA)
from webauthn import (
    generate_registration_options, verify_registration_response, options_to_json,
    generate_authentication_options, verify_authentication_response
)
from webauthn.helpers.structs import PublicKeyCredentialDescriptor

# 6. BANCO DE DADOS (SQLALCHEMY ORM OPERATORS)
from sqlalchemy import or_, func, asc, desc, and_, not_
from sqlalchemy.orm import joinedload

# 7. 🗄️ PERSISTÊNCIA: ENTIDADES DO BANCO DE DADOS (CORE + MÓDULOS PARCEIROS)
from feedin.models import (
    Usuario, EstadoCivil, Generos, Apelidos, Perfil, Parentesco,
    GrauParentesco, MembroGrupo, GrupoSocial, Local, Conexoes, Memoria,
    AtividadeLocal, VinculoUsuarioLocal, Taxonomia, LocalMidia, Convite,
    taxonomia_conexoes, ConviteAdmin, IdentidadeCivil, Postagem, PostagemComentario,
    PostagemInteracao, postagem_tags, usuarios_interesses, ReivindicacaoLocal,
    AvaliacaoLocal, Notificacao, Bloqueios, Desconexoes, MarcacaoPostagem,
    CredencialBiometrica, Publicacao, AnuncioClique, LocalAnuncio, HistoricoOcupacaoLocal,
    Cargo, Epoca, UsuarioLocalEpoca, Selo, ConquistaSelo, ModulosSistema, CoreAcaoPendente, CoreStaff, CoreDepartamento,
    CoreStaffDepartamento,
)
from feedin.modules.empresa.models import ModHomologacaoEmpresa, CadastroFeriado, EseEmpresa, EseProcessoClaim, EseAvaliacaoEmpresa
from feedin.modules.auth.models import VinculoUsuarioEmpresa, ModVinculoModulo, ModCadastroCliente

# 8. UTILITÁRIOS E FERRAMENTAS DE MANUTENÇÃO
import feedin.utils as utils
from feedin.utils import (
    salvar_imagem, processar_mudanca_nivel, obter_signo, validar_cpf_estrutura,
    salvar_imagem_modulo, sanitizar_whatsapp,
)
from feedin.tools.manutencao import CaixaFerramentasManutencao
from feedin.modules.auth.models import ModCadastroCliente

# =========================================================================
# ⚙️ CONFIGURAÇÕES ESTRUTURAIS DO CONTEXTO DO CORE
# =========================================================================

# O WebAuthn precisa saber o domínio exato do seu app
RP_ID = "boka-a-boka.com.br"
RP_NAME = "FeedIn"

# Define o fuso horário de São Paulo (que abrange Piracicaba)
fuso_sp = pytz.timezone('America/Sao_Paulo')

# Chave Mestra para Criptografia Reversível (Mantida por consistência legada)
CHAVE_MESTRA = b'VUSlvfpIeAMtezp0VfI76eArKJ6f-Xp9UsPqmZDzxlI='
fernet = Fernet(CHAVE_MESTRA)

# Fuso horário padrão do sistema
TZ_BRASIL = ZoneInfo('America/Sao_Paulo')

import threading
from flask import current_app


def _enviar_email_em_thread(app, msg):
    with app.app_context():
        try:
            mail.send(msg)
            app.logger.info(f"[EMAIL BG] Enviado para {msg.recipients}")
        except Exception as erro:
            app.logger.error(f"[EMAIL BG] Falha ao enviar para {msg.recipients}: {erro}")


def enviar_email_background(msg):
    app_obj = current_app._get_current_object()
    threading.Thread(target=_enviar_email_em_thread, args=(app_obj, msg), daemon=True).start()


def apenas_admin(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated or current_user.nivel_acesso < 9999:
            flash('Acesso restrito aos administradores do sistema.', 'danger')
            return redirect(url_for('dashboard'))
        return f(*args, **kwargs)

    return decorated_function


def generate_confirmation_token(email):
    serializer = URLSafeTimedSerializer(current_app.config['SECRET_KEY'])
    return serializer.dumps(email, salt=current_app.config['SECURITY_PASSWORD_SALT'])

def confirm_token(token, expiration=86400):
    serializer = URLSafeTimedSerializer(current_app.config['SECRET_KEY'])
    try:
        email = serializer.loads(
            token,
            salt=current_app.config['SECURITY_PASSWORD_SALT'],
            max_age=expiration
        )
    except:
        return False
    return email


@current_app.before_request
def verificar_obrigatoriedade_cpf():
    if current_user and current_user.is_authenticated:
        # 1. BIFURCAÇÃO MÓDULO: Ignora a trava do Core para clientes Auth
        if isinstance(current_user, ModCadastroCliente):
            return

        # 2. BIFURCAÇÃO CORE: Mantém o fluxo original para usuários do Core
        rotas_excecao = ['static', 'logout', 'processar_identidade', 'get_perfil', 'auth.logout', 'auth.login']

        # Mantém a verificação defensiva de LGPD
        has_lgpd_attr = hasattr(current_user, 'aceite_lgpd')

        if has_lgpd_attr and not current_user.aceite_lgpd:
            if request.endpoint not in rotas_excecao:
                return redirect(url_for('get_perfil', id_usuario=current_user.id, forcar_validacao=True))


@current_app.route('/meu-cofre')
@login_required
def exibir_cofre():
    # Buscamos o objeto de identidade vinculado ao usuário
    # Graças ao back_populates='identidade', acessamos via current_user.identidade
    identidade = current_user.identidade

    # Se 'identidade' existir, significa que o usuário completou a verificação
    tem_documento = True if identidade else False

    # Pegamos a data de verificação direto da tabela IdentidadeCivil
    data_verificacao = identidade.data_verificacao if identidade else None

    return render_template('cofre.html',
                           tem_documento=tem_documento,
                           data_verificacao=data_verificacao)


@current_app.route('/sw.js')
def serve_sw():
    return current_app.send_static_file('js/sw.js')


@current_app.route('/favicon.ico')
def favicon():
    return current_app.send_static_file('imagens/favicon.png')


@current_app.route('/local/<int:local_id>')
@login_required
def perfil_local(local_id):
    database.session.rollback()

    import random
    from sqlalchemy import func
    from sqlalchemy.orm import joinedload
    from feedin.models import (
        Local,
        VinculoUsuarioLocal,
        AtividadeLocal,
        Taxonomia,
        Postagem,
        postagem_tags,
        Epoca,
        AvaliacaoLocal,
        Usuario,
    )
    from feedin.modules.empresa.models import EseProcessoClaim, EseEmpresa

    # OTIMIZAÇÃO: Traz o local e já carrega os relacionamentos
    local = Local.query.get_or_404(local_id)

    # Telemetria do Local
    print(f"\n[TELEMETRIA] Carregando perfil para o Local ID recebido da rota: {local_id} (Tipo: {type(local_id)})")
    print(f"[TELEMETRIA] Dados do Banco -> Local.id: {local.id} | Nome: {local.nome} | id_empreendedor: {local.id_empreendedor} | status_operacional: {local.status_operacional}")

    todos_claims = EseProcessoClaim.query.filter_by(local_id=local_id).all()
    print(f"[TELEMETRIA] Total de registros encontrados na tabela ese_processo_claim para este local: {len(todos_claims)}")

    for c in todos_claims:
        print(f"   |- Claim ID: {c.id} | local_id no banco: {c.local_id} (Tipo: {type(c.local_id)}) | status_processo: '{c.status_processo}' | token: {c.token_validacao[:8] if c.token_validacao else 'N/A'}...")

    # Executa a consulta oficial de filtragem
    ultimo_processo = EseProcessoClaim.query.filter(
        EseProcessoClaim.local_id == local_id,
        EseProcessoClaim.status_processo.in_(['em_andamento', 'concluido', 'suspeito_bloqueado'])
    ).order_by(EseProcessoClaim.id.desc()).first()

    status_atual = 'livre'
    if ultimo_processo:
        status_atual = ultimo_processo.status_processo
        print(f"[TELEMETRIA] Capturado processo ativo com sucesso! Status selecionado: '{status_atual}'")
    else:
        print("[TELEMETRIA] Nenhum processo ativo ('em_andamento', 'concluido') foi capturado no filtro oficial. Forçando status: 'livre'")

    # 🌟 0. VERIFICAÇÃO INTELIGENTE DE EMPRESA HOMOLOGADA (NOVA PONTE COMERCIAL)
    # Se o status do claim for concluído, buscamos a empresa instalada neste local
    if status_atual == 'concluido':
        empresa_vinculada = EseEmpresa.query.filter_by(local_id=local.id).first()
        if empresa_vinculada:
            print(f"[TELEMETRIA] 🏢 Empresa homologada encontrada (ID: {empresa_vinculada.id}). Redirecionando para o Perfil Comercial!")
            return redirect(url_for('empresa.perfil_comercial_empresa', empresa_uuid=empresa_vinculada.id))

    print(f"[TELEMETRIA] Injetando no Jinja2 -> status_claim='{status_atual}'\n")

    # 1. GARANTIA DE VARIÁVEIS
    tags_dos_amigos = []
    atividades_formatadas = []

    # RECUPERAÇÃO DAS ÉPOCAS
    epocas_todas = Epoca.query.order_by(Epoca.ordem_cronologica.asc()).all()

    # 2. VERIFICAÇÃO DE VÍNCULO DO USUÁRIO
    vinculo_explicito = VinculoUsuarioLocal.query.filter_by(
        usuario_id=current_user.id,
        local_id=local_id
    ).first()

    vinculo_atividade = AtividadeLocal.query.filter_by(
        id_criador=current_user.id,
        id_local=local_id
    ).first()

    usuario_segue = True if (vinculo_explicito or vinculo_atividade) else False

    # 3. CAPTURA DE TAGS DE AFINIDADE DO PERÍMETRO
    try:
        lista_ids_interesse = [amigo.id for amigo in current_user.amigos]
        lista_ids_interesse.append(current_user.id)

        tags_dos_amigos = database.session.query(Taxonomia).join(postagem_tags) \
            .join(Postagem).filter(
            Postagem.id_local == local_id,
            Postagem.id_usuario.in_(lista_ids_interesse)
        ).distinct().all()
    except Exception as e:
        print(f"Erro ao buscar tags: {e}")

    # 4. CAPTURA E FILTRAGEM DAS POSTAGENS
    postagens_totais_local = Postagem.query.filter(
        Postagem.id_local == local_id,
        Postagem.ativo == True
    ).options(
        joinedload(Postagem.autor),
        joinedload(Postagem.tags_afinidade)
    ).all()

    # Deduplica por ID para evitar contagem inflamada por múltiplas tags/joins
    postagens_unicas_map = {p.id: p for p in postagens_totais_local}
    total_posts_reais = len(postagens_unicas_map)
    posts_exibidos_contador = 0
    posts_ocultos_por_tema = 0

    meus_interesses_ids = []
    if current_user.is_authenticated and hasattr(current_user.perfil, 'tags_seguidas'):
        meus_interesses_ids = [t.id for t in current_user.perfil.tags_seguidas]

    # Extrai os IDs das tags seguidas UMA ÚNICA VEZ antes do loop
    tags_usuario_segue = (
        {t.id for t in current_user.interesses.all()}
        if current_user.is_authenticated else set()
    )

    cards_de_respiro_restantes = 0

    for p in postagens_unicas_map.values():
        tags_da_postagem = {t.id for t in p.tags_afinidade}

        # Postagens sem tags são privadas e não entram na linha do tempo do local
        if not tags_da_postagem:
            continue

        # Basta o usuário seguir ao menos uma tag da postagem para ela ser exibida
        liberado = bool(tags_da_postagem & tags_usuario_segue)

        if liberado:
            posts_exibidos_contador += 1
            anuncio_gerado = None

            if cards_de_respiro_restantes > 0:
                cards_de_respiro_restantes -= 1
            else:
                if random.random() < 0.25:
                    # 🛡️ PROTEÇÃO CONTRA O ERRNO 22 NA PUBLICIDADE
                    try:
                        anuncio_gerado = obter_publicidade_contextual(p, local_contexto_id=local.id)

                        if isinstance(anuncio_gerado, list) and len(anuncio_gerado) > 0:
                            anuncio_gerado = random.choice(anuncio_gerado)

                        if anuncio_gerado:
                            cards_de_respiro_restantes = 2
                    except Exception as err_pub:
                        print(f"⚠️ [AVISO] Falha ao capturar publicidade contextual: {err_pub}")
                        anuncio_gerado = None

            atividades_formatadas.append({
                'id': p.id,
                'eh_anuncio': True if anuncio_gerado else False,
                'tipo_card': 'postagem',
                'tipo': 'postagem',
                'data_criacao': p.data_criacao,
                'data_comentario': p.data_criacao,
                'autor_objeto': p.autor,
                'autor': p.autor,
                'usuario': p.autor,
                'conteudo_exibicao': p.conteudo,
                'conteudo': p.conteudo,
                'mensagem': p.conteudo,
                'objeto_original': p,
                'anuncio': anuncio_gerado,
                'pessoas_marcadas': p.pessoas_marcadas_confirmadas,
                'id_usuario': p.id_usuario
            })
        else:
            posts_ocultos_por_tema += 1

    atividades = sorted(atividades_formatadas, key=lambda x: x['data_criacao'], reverse=True)

    # 5. Relatos aleatórios do estabelecimento (SQLite)
    # 🔎 DIAGNÓSTICO DE AVALIAÇÕES DO LOCAL
    todas_do_local = AvaliacaoLocal.query.filter_by(id_local=local.id).all()

    relatos_estabelecimento = (
        AvaliacaoLocal.query.filter(
            AvaliacaoLocal.id_local == local.id,
            AvaliacaoLocal.feedback.isnot(None),
            func.trim(AvaliacaoLocal.feedback) != ''
        )
        .order_by(func.random())
        .limit(1)
        .all()
    )

    ids_usuarios_relatos = [r.id_usuario for r in relatos_estabelecimento if r.id_usuario]
    usuarios_relatos_map = {}
    if ids_usuarios_relatos:
        usuarios_relatos = (
            Usuario.query.options(joinedload(Usuario.perfil))
            .filter(Usuario.id.in_(set(ids_usuarios_relatos)))
            .all()
        )
        usuarios_relatos_map = {u.id: u for u in usuarios_relatos}

    # 6. RENDERIZAÇÃO NO TEMPLATE TRADICIONAL (Caso não seja empresa homologada)
    return render_template('locais/perfil_local.html',
                           local=local,
                           atividades=atividades,
                           posts_exibidos_contador=posts_exibidos_contador,
                           total_posts_reais=total_posts_reais,
                           total_atividades=total_posts_reais,
                           sugestoes_nicho=tags_dos_amigos,
                           usuario_segue=usuario_segue,
                           context_origem='perfil_local',
                           exibir_como_flyer=True,
                           meus_interesses_ids=meus_interesses_ids,
                           rating_data=local.get_rating_data(),
                           status_claim=status_atual,
                           epocas_todas=epocas_todas,
                           avaliacoes=relatos_estabelecimento,
                           posts_ocultos_por_tema=posts_ocultos_por_tema,
                           usuarios_relatos_map=usuarios_relatos_map)


@current_app.route('/alterar-senha', methods=['GET', 'POST'])
@login_required
def alterar_senha():
    if request.method == 'POST':
        # 1. Coleta os dados do formulário
        senha_atual = request.form.get('senha_atual')
        nova_senha = request.form.get('nova_senha')
        confirmacao = request.form.get('confirma_senha')

        # 2. Validações
        if not bcrypt.check_password_hash(current_user.senha, senha_atual):
            flash('A senha atual está incorreta.', 'danger')
            return redirect(url_for('configuracoes', aba='seguranca'))

        if nova_senha != confirmacao:
            flash('As novas senhas não coincidem.', 'danger')
            return redirect(url_for('configuracoes', aba='seguranca'))

        if len(nova_senha) < 6:
            flash('A nova senha deve ter pelo menos 6 caracteres.', 'danger')
            return redirect(url_for('configuracoes', aba='seguranca'))

        # 3. Processo de salvamento
        try:
            hashed_password = bcrypt.generate_password_hash(nova_senha).decode('utf-8')
            current_user.senha = hashed_password
            database.session.commit()
            flash('Sua senha foi atualizada com sucesso!', 'success')
        except Exception as e:
            database.session.rollback()
            print(f"Erro ao salvar no banco: {e}")
            flash('Erro interno ao atualizar a senha.', 'danger')

    # Este último return deve estar alinhado com o primeiro 'if'
    # Ele garante que se for um 'GET', o usuário volta para a tela certa
    return redirect(url_for('configuracoes', aba='seguranca'))


try:
    from feedin import csrf

    isencao_csrf = csrf.exempt
except ImportError:
    # Se você não usa um objeto CSRF global, cria um decorador fantasma
    def isencao_csrf(f):
        return f


def obter_serializador():
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"])


from flask_mail import Message
from sqlalchemy import func


@current_app.route('/esqueci-senha', methods=['GET', 'POST'])
def esqueci_senha():
    form = FormEsqueceuSenha()

    if form.validate_on_submit():
        email_digitado = (form.email.data or '').strip().lower()
        user = Usuario.query.filter(func.lower(Usuario.email) == email_digitado).first()

        flash('Se o e-mail existir em nossa base, as instruções de recuperação foram enviadas.', 'info')

        if user:
            s = obter_serializador()
            token = s.dumps(user.email, salt='recuperacao-senha-salt')
            link_recuperacao = url_for('resetar_senha', token=token, _external=True)

            remetente = (
                current_app.config.get('MAIL_DEFAULT_SENDER')
                or current_app.config.get('MAIL_USERNAME')
            )
            nome_usuario = getattr(user, 'nome', None) or 'usuário'

            msg = Message(
                subject='Recuperação de senha - FeedIn',
                sender=remetente,
                recipients=[user.email],
                body=(
                    f"Olá, {nome_usuario}!\n\n"
                    f"Recebemos uma solicitação para redefinir a senha da sua conta no FeedIn.\n"
                    f"Acesse o link abaixo (válido por 30 minutos):\n{link_recuperacao}\n\n"
                    f"Se você não solicitou esta alteração, ignore este e-mail."
                ),
                html=(
                    f"<p>Olá, <strong>{nome_usuario}</strong>!</p>"
                    f"<p>Recebemos uma solicitação para redefinir a senha da sua conta no <strong>FeedIn</strong>.</p>"
                    f"<p><a href=\"{link_recuperacao}\">Clique aqui para redefinir sua senha</a> (válido por 30 minutos).</p>"
                    f"<p><small>Se você não solicitou esta alteração, ignore este e-mail.</small></p>"
                )
            )

            try:
                mail.send(msg)
                current_app.logger.info(f"[CORE ESQUECI SENHA] E-mail de recuperação enviado para {user.email}")
            except Exception as e:
                current_app.logger.error(f"[CORE ESQUECI SENHA] Falha ao enviar e-mail para {user.email}: {e}")

        return redirect(url_for('login'))

    return render_template('esqueci_senha.html', form=form)


@current_app.route('/resetar-senha/<token>', methods=['GET', 'POST'])
def resetar_senha(token):
    s = obter_serializador()
    try:
        # Valida se o token é bom e tem menos de 30 minutos
        email = s.loads(token, salt='recuperacao-senha-salt', max_age=1800)
    except Exception:
        flash('O link de recuperação é inválido ou expirou.', 'danger')
        return redirect(url_for('esqueci_senha'))

    # Busca o usuário dono do token
    user = Usuario.query.filter_by(email=email).first_or_404()

    if request.method == 'POST':
        nova_senha = request.form.get('senha')
        confirmacao = request.form.get('confirmacao_senha')

        # Validações idênticas às que você já usa
        if nova_senha != confirmacao:
            flash('As novas senhas não coincidem.', 'danger')
            return render_template('resetar_senha.html', token=token)

        if len(nova_senha) < 6:
            flash('A nova senha deve ter pelo menos 6 caracteres.', 'danger')
            return render_template('resetar_senha.html', token=token)

        # Processo de salvamento idêntico ao seu 'alterar_senha'
        try:
            hashed_password = bcrypt.generate_password_hash(nova_senha).decode('utf-8')
            user.senha = hashed_password
            database.session.commit()
            flash('Sua senha foi atualizada com sucesso! Já pode acessar a plataforma.', 'success')
            return redirect(url_for('login'))
        except Exception as e:
            database.session.rollback()
            print(f"Erro ao salvar nova senha no banco: {e}")
            flash('Erro interno ao atualizar a senha.', 'danger')

    return render_template('resetar_senha.html', token=token)


@current_app.route('/confirmar-email/<token>')
def confirmar_email(token):
    # 1. Decodifica o token
    email = confirm_token(token)

    if not email:
        flash('O link de confirmação é inválido ou expirou.', 'danger')
        return redirect(url_for('login'))

    # 2. Busca o usuário
    usuario = Usuario.query.filter_by(email=email).first_or_404()

    # 3. ATIVAÇÃO (Sem Login Automático)
    if not usuario.active:
        usuario.active = True
        database.session.commit()
        # Mensagem clara para o usuário saber que o próximo passo é logar
        flash('E-mail confirmado com sucesso! Agora, acesse sua conta com sua senha para continuar.', 'success')
    else:
        flash('Esta conta já foi ativada anteriormente. Basta fazer login.', 'info')

    # 4. Redireciona para o login (Onde ele terá que provar que sabe a senha)
    return redirect(url_for('login'))

def notify(message, type):
    """
    Função genérica para enviar notificações ao usuário.
    Tipos sugeridos (Bootstrap): 'success', 'danger', 'warning', 'info'
    """
    # Você pode adicionar lógica extra aqui, como logs ou traduções
    flash(message, type)


from flask import redirect, url_for, flash, session, make_response, current_app
from flask_login import logout_user, login_required


@current_app.route("/logout")
@login_required
def realizar_logout():
    # 1. Pega a origem do usuário antes de mexer na sessão
    veio_do_hub = session.get('navegacao_via_hub', False)

    # 2. Desloga do Flask-Login
    logout_user()

    # 3. Dispara o Flash ANTES de limpar a sessão para garantir que ele seja entregue na próxima tela
    flash("Sessão encerrada com sucesso. Até logo!", "info")

    # 4. Limpa as variáveis da sessão
    session.clear()
    session.modified = True

    # 5. Define a rota de destino
    destino = url_for('central_hub') if veio_do_hub else url_for('index')
    response = make_response(redirect(destino))

    # 6. Força a expiração e destruição do cookie no navegador casando os parâmetros
    domain = current_app.config.get('SESSION_COOKIE_DOMAIN')
    response.delete_cookie('session', path='/', domain=domain)

    return response

@current_app.route("/login", methods=["GET", "POST"])
def login():
    # -------------------------------------------------------------------------
    # 🛡️ TRAVA ANTILOOP / ISOLAMENTO CORE vs MÓDULO
    # -------------------------------------------------------------------------
    # Só faz auto-redirect se o usuário logado for realmente um Usuário do Core (ID numérico/int).
    # Se for um Cliente de Módulo (UUID), ignora e mostra a tela de login do Core!
    is_usuario_core = current_user.is_authenticated and isinstance(getattr(current_user, 'id', None), int)

    if is_usuario_core:
        # Se logado e com CPF ok -> Feed. Se logado sem CPF -> Perfil (onde a modal aparecerá)
        target = 'dashboard' if current_user.aceite_lgpd else 'get_perfil'
        return redirect(url_for(target, id_usuario=current_user.id))

    session.permanent = True
    form_login = FormLogin()

    if form_login.validate_on_submit():
        email_limpo = form_login.email.data.strip().lower()
        usuario = Usuario.query.filter_by(email=email_limpo).first()

        if usuario and bcrypt.check_password_hash(usuario.senha, form_login.senha.data):
            if usuario.active:
                # 🟢 Efetiva o login no Flask-Login (substitui a identidade na sessão)
                login_user(usuario, remember=True)

                # 🧹 Limpa resíduos de chaves de módulos passados para garantir ambiente limpo no Core
                session.pop('cliente_modulo_id', None)
                session.pop('modulo_slug_atual', None)

                # --- AJUSTE DE CONEXÃO VIA QR CODE (INDICADOR) ---
                id_padrinho = request.cookies.get('feedin_indicador_id')
                conexao_criada = False

                if id_padrinho and int(id_padrinho) != usuario.id:
                    # Tenta criar a conexão automaticamente na árvore/rede
                    sucesso = criar_conexao(id_remetente=usuario.id, id_destinatario=int(id_padrinho))
                    if sucesso:
                        flash("Você se conectou à rede de indicação!", "success")
                        conexao_criada = True
                # --------------------------------------------------

                # DETERMINAÇÃO DO DESTINO DO USUÁRIO
                # 1. Sem LGPD? Vai pro Perfil/Dashboard (a modal vai travar lá)
                if not usuario.aceite_lgpd:
                    flash("Validação de identidade necessária.", "info")
                    target_url = url_for('get_perfil', id_usuario=usuario.id)

                # 2. Nível baixo? Completa os dados
                elif usuario.nivel_acesso < 10:
                    flash('Bem-vindo! Vamos completar seu perfil.', 'info')
                    target_url = url_for("get_perfil", id_usuario=usuario.id)

                # 3. Tudo OK? Feed direto.
                else:
                    flash(f"Olá, {usuario.username}!", "success")
                    target_url = url_for("dashboard")

                # Se uma conexão foi processada, criamos a resposta explicitamente para limpar o cookie
                if id_padrinho:
                    resposta = make_response(redirect(target_url))
                    resposta.set_cookie('feedin_indicador_id', '', expires=0)
                    return resposta

                return redirect(target_url)

            else:
                flash('Usuário requer ativação. Verifique seu e-mail.', 'warning')
        else:
            flash('E-mail e/ou senha incorretos.', 'danger')

    tem_biometria = request.cookies.get('biometria_ativa') == 'true'

    return render_template('login.html', form=form_login, tem_biometria=tem_biometria)


@current_app.route('/biometria/login/opcoes', methods=['POST'])
def login_opcoes():
    """1. Gera o desafio de segurança para o celular tentar autenticar"""
    dados = request.get_json()
    email = dados.get('email')

    usuario = Usuario.query.filter_by(email=email).first()
    if not usuario or not usuario.biometrias:
        return jsonify({'status': 'erro', 'mensagem': 'Biometria não configurada para este usuário'}), 404

    # Lista as credenciais permitidas para este usuário
    credenciais_permitidas = [
        PublicKeyCredentialDescriptor(id=c.credential_id.encode('utf-8'))
        for c in usuario.biometrias
    ]

    opcoes = generate_authentication_options(
        rp_id=RP_ID,
        allow_credentials=credenciais_permitidas,
    )

    # Salva o desafio na sessão do Flask para validar no próximo passo
    session['authentication_challenge'] = opcoes.challenge.decode('utf-8')
    session['auth_user_id'] = usuario.id

    return options_to_json(opcoes)


@current_app.route('/biometria/login/verificar', methods=['POST'])
def login_verificar():
    """2. Confere a resposta do Face ID e faz o login do usuário"""
    dados_resposta = request.get_json()
    desafio_salvo = session.get('authentication_challenge')
    user_id = session.get('auth_user_id')

    if not desafio_salvo or not user_id:
        return jsonify({'status': 'erro', 'mensagem': 'Sessão de login expirada'}), 400

    usuario = Usuario.query.get(user_id)
    # Busca a chave pública que salvamos no passo de ativação
    credencial_banco = CredencialBiometrica.query.filter_by(
        credential_id=dados_resposta.get('id'),
        user_id=user_id
    ).first()

    if not credencial_banco:
        return jsonify({'status': 'erro', 'mensagem': 'Credencial não encontrada'}), 400

    try:
        verificacao = verify_authentication_response(
            credential=dados_resposta,
            expected_challenge=desafio_salvo.encode('utf-8'),
            expected_origin=f"https://{RP_ID}",
            expected_rp_id=RP_ID,
            credential_public_key=credencial_banco.public_key.encode('utf-8'),
            credential_current_sign_count=credencial_banco.sign_count,
        )

        # Atualiza o contador de uso da chave (exigência de segurança do WebAuthn)
        credencial_banco.sign_count = verificacao.new_sign_count
        database.session.commit()

        # LOGADO COM SUCESSO! O Flask assume a sessão do usuário aqui
        login_user(usuario)

        return jsonify({'status': 'sucesso', 'redirecionar': '/dashboard'})  # Altere para sua rota pós-login

    except Exception as e:
        return jsonify({'status': 'erro', 'mensagem': 'Falha na autenticação biométrica'}), 400


@current_app.route('/biometria/login/opcoes', methods=['POST'])
def biometria_login_opcoes():
    """1. Gera o desafio de segurança para o dispositivo do usuário tentar autenticar"""
    dados = request.get_json()
    email = dados.get('email')

    usuario = Usuario.query.filter_by(email=email).first()
    if not usuario or not usuario.biometrias:
        return jsonify({'status': 'erro', 'mensagem': 'Biometria não configurada'}), 404

    credenciais_permitidas = [
        PublicKeyCredentialDescriptor(id=c.credential_id.encode('utf-8'))
        for c in usuario.biometrias
    ]

    # Ajustado para o nome real da sua máquina: generate_authentication_options
    opcoes = generate_authentication_options(
        rp_id=RP_ID,
        allow_credentials=credenciais_permitidas,
    )

    session['authentication_challenge'] = opcoes.challenge.decode('utf-8')
    session['auth_user_id'] = usuario.id

    return options_to_json(opcoes)


@current_app.route('/biometria/login/verificar', methods=['POST'])
def biometria_login_verificar():
    """2. Confere a resposta do sensor biométrico e realiza o login"""
    dados_resposta = request.get_json()
    desafio_salvo = session.get('authentication_challenge')
    user_id = session.get('auth_user_id')

    if not desafio_salvo or not user_id:
        return jsonify({'status': 'erro', 'mensagem': 'Sessão expirada'}), 400

    usuario = Usuario.query.get(user_id)
    credencial_banco = CredencialBiometrica.query.filter_by(
        credential_id=dados_resposta.get('id'),
        user_id=user_id
    ).first()

    if not credencial_banco:
        return jsonify({'status': 'erro', 'mensagem': 'Credencial não encontrada'}), 400

    try:
        # Ajustado para o nome real da sua máquina: verify_authentication_response
        verificacao = verify_authentication_response(
            credential=dados_resposta,
            expected_challenge=desafio_salvo.encode('utf-8'),
            expected_origin=f"https://{RP_ID}",
            expected_rp_id=RP_ID,
            credential_public_key=credencial_banco.public_key.encode('utf-8'),
            credential_current_sign_count=credencial_banco.sign_count,
        )

        credencial_banco.sign_count = verificacao.new_sign_count
        database.session.commit()

        login_user(usuario)
        return jsonify({'status': 'sucesso', 'redirecionar': '/dashboard'})

    except Exception as e:
        return jsonify({'status': 'erro', 'mensagem': 'Falha na autenticação biométrica'}), 400


import os
import base64
from flask import request, jsonify, session, render_template
from flask_login import login_required, current_user
from feedin import database, bcrypt
from feedin.models import Usuario, CredencialBiometrica


# ==========================================
# 1. CADASTRO: GERAR DESAFIO (ÁREA LOGADA) - CORRIGIDO!
# ==========================================
@current_app.route('/ativar-biometria', methods=['POST'])
@csrf.exempt  # <--- ISSO É VITAL para o fetch do JavaScript funcionar
@login_required
def ativar_biometria():
    # Ignoramos qualquer dado vindo do JS. Usamos APENAS o usuário da sessão.
    usuario = current_user

    try:
        # Gera o desafio (Challenge)
        challenge_bytes = os.urandom(32)
        challenge = base64.urlsafe_b64encode(challenge_bytes).decode('utf-8').rstrip('=')

        # ID do usuário (vindo do banco pela sessão)
        user_id_str = str(usuario.id)
        user_id_b64url = base64.urlsafe_b64encode(user_id_str.encode('utf-8')).decode('utf-8').rstrip('=')

        # Opções para o sensor do aparelho
        registration_options = {
            "publicKey": {
                "challenge": challenge,
                "rp": {"name": "FeedIn", "id": request.host.split(':')[0]},
                "user": {
                    "id": user_id_b64url,
                    "name": usuario.email,
                    "displayName": usuario.username or usuario.email
                },
                "pubKeyCredParams": [{"type": "public-key", "alg": -7}, {"type": "public-key", "alg": -257}],
                "authenticatorSelection": {"userVerification": "preferred"},
                "timeout": 60000,
                "attestation": "none"
            }
        }

        session['biometria_challenge'] = challenge
        session['biometria_user_id'] = usuario.id

        return jsonify({"status": "sucesso", "options": registration_options})

    except Exception as e:
        return jsonify({"status": "erro", "mensagem": str(e)}), 500


# ==========================================
# 2. CADASTRO: SALVAR NO BANCO
# ==========================================
@current_app.route('/concluir-cadastro-biometria', methods=['POST'])
@csrf.exempt
def concluir_cadastro_biometria():
    dados = request.get_json() or {}
    usuario_id = session.get('biometria_user_id')
    challenge_salvo = session.get('biometria_challenge')

    if not usuario_id or not challenge_salvo:
        return jsonify({"status": "erro", "mensagem": "Sessão expirada. Recomece."}), 400

    try:
        credential_id = dados.get('id')  # Usamos o ID enviado do front
        public_key_b64 = dados.get('response', {}).get('attestationObject')

        if not credential_id or not public_key_b64:
            return jsonify({"status": "erro", "mensagem": "Dados biométricos incompletos."}), 400

        # Gravação usando a estrutura real confirmada do seu banco
        nova_credencial = CredencialBiometrica(
            user_id=usuario_id,
            credential_id=credential_id,
            public_key=public_key_b64,
            sign_count=0
        )

        database.session.add(nova_credencial)
        database.session.commit()

        session.pop('biometria_challenge', None)
        session.pop('biometria_user_id', None)

        resposta = jsonify({"status": "sucesso"})
        resposta.set_cookie('biometria_ativa', 'true', max_age=31536000, httponly=False, samesite='Lax')
        return resposta

    except Exception as e:
        database.session.rollback()
        return jsonify({"status": "erro", "mensagem": f"Erro interno: {str(e)}"}), 500


# ==========================================
# 3. LOGIN: GERAR DESAFIO (INVISÍVEL / COFRE)
# ==========================================
@current_app.route('/login-biometria-challenge', methods=['POST'])
@login_required
def login_biometrico_desafio():
    challenge_bytes = os.urandom(32)
    # Alinhado com o mesmo padrão urlsafe do cadastro
    challenge_b64 = base64.urlsafe_b64encode(challenge_bytes).decode('utf-8').rstrip('=')

    session['login_challenge'] = challenge_b64
    rp_id = "feedin.boka-a-boka.com.br"

    # Busca amarrada à sua classe real
    credenciais_usuario = CredencialBiometrica.query.filter_by(user_id=current_user.id).all()
    credential_ids = [c.credential_id for c in credenciais_usuario]

    if not credential_ids:
        return jsonify({
            "status": "erro",
            "mensagem": "Nenhuma chave cadastrada neste dispositivo."
        }), 400

    return jsonify({
        "status": "sucesso",
        "challenge": challenge_b64,
        "rpId": rp_id,
        "credential_ids": credential_ids
    })


# ==========================================
# 4. LOGIN: VERIFICAR ASSINATURA E ENTRAR
# ==========================================
@current_app.route('/verificar-login-biometria', methods=['POST'])
def verificar_login_biometria():
    dados = request.get_json() or {}
    challenge_salvo = session.get('login_challenge')

    if not challenge_salvo:
        return jsonify({"status": "erro", "mensagem": "Desafio expirado. Tente novamente."}), 400

    credential_id = dados.get('id')
    signature = dados.get('response', {}).get('signature')

    if not credential_id or not signature:
        return jsonify({"status": "erro", "mensagem": "Assinatura incompleta."}), 400

    try:
        # Busca corrigida para bater com o banco
        credencial = CredencialBiometrica.query.filter_by(credential_id=credential_id).first()

        if not credencial:
            return jsonify({"status": "erro", "mensagem": "Dispositivo não reconhecido."}), 404

        # Fluxo de sessão do FeedIn
        session['user_id'] = credencial.user_id
        session['logged_in'] = True
        session.pop('login_challenge', None)

        return jsonify({"status": "sucesso", "redirect": "/feed"})

    except Exception as e:
        return jsonify({"status": "erro", "mensagem": f"Erro interno: {str(e)}"}), 500


@current_app.route('/login-biometrico', methods=['POST'])
def login_biometrico():
    print("DEBUG VPS: Tentativa de login via biometria iniciada!")

    dados = request.get_json()
    credential_id = dados.get('id')  # O ID que o navegador achou no hardware

    if not credential_id:
        return jsonify({"status": "erro", "mensagem": "Nenhuma credencial informada."}), 400

    try:
        credencial = CredencialBiometrica.query.filter_by(credential_id=credential_id).first()

        if credencial:
            # CORRIGIDO: O nome da coluna na tabela é 'user_id', e não 'usuario_id'
            usuario = Usuario.query.get(credencial.user_id)
            if usuario:
                # CORRIGIDO: Verifique se no resto do seu sistema você usa 'user_id' ou 'usuario_id' na sessão!
                session['usuario_id'] = usuario.id
                session['logged_in'] = True

                print(f"DEBUG VPS: Usuário {usuario.email} logado com sucesso via Face ID/Digital!")
                # Ajuste o redirecionamento abaixo para a rota real do seu Feed
                return jsonify({"status": "sucesso", "redirecionar": "/feed"})

        return jsonify({"status": "erro", "mensagem": "Biometria não reconhecida ou não vinculada a esta conta."}), 401

    except Exception as e:
        database.session.rollback()
        print(f"Erro no login biometrico: {str(e)}")
        return jsonify({'status': 'erro', 'mensagem': f'Erro interno no servidor: {str(e)}'}), 500


@current_app.route("/newuser", methods=["GET", "POST"])
def newuser():
    logout_user()
    email_vindo_do_email = request.args.get('email_prefill', '')

    # 🕵️‍♂️ RESOLUÇÃO DE PADRINHOS (HIERARQUIA DE PRIORIDADE)
    token_url = request.args.get('token_pioneiro')
    convite_validado = ConviteAdmin.query.filter_by(token=token_url, usado=False).first() if token_url else None

    if convite_validado:
        # Se há token válido de Admin, ele manda no fluxo
        id_indicador_final = convite_validado.id_admin
    else:
        # Se não há token, busca primeiro no Cookie (QR Code), depois no form/args (WhatsApp Antigo)
        id_indicador_final = request.cookies.get('feedin_indicador_id') or \
                             request.form.get('indicado_por') or \
                             request.args.get('indicado_por')

    form_newuser = FormNewUser(email=email_vindo_do_email)

    if form_newuser.validate_on_submit():
        # Busca se o e-mail já existe
        usuario_existente = Usuario.query.filter_by(email=form_newuser.email.data).first()

        if usuario_existente:
            if usuario_existente.active:
                flash('Este e-mail já está cadastrado e ativo. Faça login.', 'info')
                return redirect(url_for('login'))
            else:
                # O e-mail existe mas NÃO está ativo. Atualiza dados e reenvia e-mail.
                usuario_existente.username = form_newuser.usuario.data
                usuario_existente.senha = bcrypt.generate_password_hash(form_newuser.senha.data).decode('utf-8')
                usuario_existente.id_indicador = id_indicador_final

                user_para_email = usuario_existente
                msg_flash = 'Lembramos de você! O link de ativação foi reenviado para o seu e-mail.'
        else:
            # Fluxo de criação total do zero
            try:
                senha_hash = bcrypt.generate_password_hash(form_newuser.senha.data).decode('utf-8')
                novo_usuario = Usuario(
                    username=form_newuser.usuario.data,
                    email=form_newuser.email.data,
                    senha=senha_hash,
                    active=False,
                    nivel_acesso=1,
                    fs_uniquifier=str(uuid.uuid4()),
                    id_indicador=id_indicador_final
                )

                # Regra de pioneiro baseada na data final do Beta
                fim_beta = current_app.config.get('DATA_FIM_BETA')
                agora = datetime.now(timezone.utc)

                if agora <= fim_beta:
                    # Se foi indicado por Admin (IDs 1 ou 2), ganha o selo na hora
                    if str(id_indicador_final) in ['1', '2']:
                        novo_usuario.is_pioneiro = True

                # Queima o token do Admin se ele de fato foi utilizado neste fluxo
                if convite_validado:
                    convite_validado.usado = True

                database.session.add(novo_usuario)
                user_para_email = novo_usuario
                msg_flash = 'Conta criada! Verifique seu e-mail para confirmar a ativação.'

            except Exception as e:
                database.session.rollback()
                print(f"ERRO NO CADASTRO: {e}")
                flash('Erro ao processar cadastro.', 'danger')
                return render_template("newuser.html", form=form_newuser, id_indicador=id_indicador_final)

        # Parte comum: Salvar, Limpar Cookie de Indicação e Enviar E-mail
        try:
            database.session.commit()

            token = generate_confirmation_token(user_para_email.email)
            confirm_url = url_for('confirmar_email', token=token, _external=True)

            msg = Message(
                'Confirme seu e-mail no FeedIn!',
                sender=current_app.config.get('MAIL_USERNAME'),
                recipients=[user_para_email.email]
            )
            msg.body = f'Olá {user_para_email.username}! Clique no link para ativar sua conta: {confirm_url}'
            enviar_email_background(msg)

            flash(msg_flash, 'warning')

            # 🧹 LIMPEZA SEGURA: Prepara a resposta e remove o cookie para fechar o ciclo
            resposta = make_response(redirect(url_for('login')))
            resposta.delete_cookie('feedin_indicador_id')
            return resposta

        except Exception as e:
            database.session.rollback()
            print(f"ERRO CADASTRO/CONFIRMACAO: {e}")
            flash('Erro ao processar cadastro ou agendar e-mail de confirmação.', 'danger')

    return render_template("newuser.html", form=form_newuser, id_indicador=id_indicador_final)


@current_app.template_filter('formatar_postagem')
def formatar_postagem(texto):
    if not texto:
        return ""

    # 1. Escapa caracteres perigosos para evitar falhas de layout e XSS Injection
    texto_seguro = str(escape(texto))

    # 2. Converte a formatação estilo WhatsApp (* e _) para o padrão do Markdown (** e *)
    texto_processado = re.sub(r'\*(.*?)\*', r'**\1**', texto_seguro)  # Negrito
    texto_processado = re.sub(r'_(.*?)_', r'*\1*', texto_processado)  # Itálico

    # 3. Transforma em HTML ativando a extensão 'nl2br' (New Line to BR)
    # Ela força o interpretador do Markdown a converter todo \n em <br> automaticamente
    html_puro = markdown.markdown(texto_processado, extensions=['nl2br'])

    # 4. Retorna como Markup seguro para o Jinja2 renderizar os <br> e as tags de estilo na tela
    return Markup(html_puro)


@current_app.route("/", methods=["GET", "POST"])
def index():
    # Se não estiver logado OU se for um cliente de módulo (não Usuario do Core)
    # Identifica se é um usuário do Core (ID numérico/int)
    is_usuario_core = current_user.is_authenticated and isinstance(getattr(current_user, 'id', None), int)

    if not is_usuario_core:
        # Se for um cliente de Módulo ou visitante, manda para o login do Core ou da Landing Page
        return redirect(url_for('login'))

    # 1. LÓGICA PARA USUÁRIOS LOGADOS
    if current_user.is_authenticated:
        if current_user.nivel_acesso < 10:
            return redirect(url_for('get_perfil', id_usuario=current_user.id))
        return redirect(url_for('dashboard'))

    # 2. LÓGICA PARA VISITANTES (POST - Funil)
    if request.method == "POST":
        nome_lead = request.form.get("nome")
        email_lead = request.form.get("email")
        interesse = request.form.get("interesse")

        sucesso = enviar_email_nutricao(nome_lead, email_lead, interesse)

        if sucesso:
            flash(f"Olá {nome_lead}! Verifique seu e-mail sobre {interesse}.", "success")
        else:
            flash("Ocorreu um problema no envio, mas estamos trabalhando nisso!", "danger")

        return redirect(url_for('index'))

    # 3. LÓGICA PARA VISITANTES (GET - Landing Page)
    import random
    from feedin.models import Postagem, Usuario, Local, Taxonomia

    # Inicialização segura
    usuarios_reais = []
    locais_reais_ativos = []
    locais_reais_aguardando = []
    tags_reais = []

    # 3.1 Últimas postagens ativas (Unificamos a query aqui!)
    posts_base = Postagem.query.filter_by(ativo=True).order_by(Postagem.data_criacao.desc()).limit(50).all()
    posts_aleatorios = random.sample(posts_base, min(len(posts_base), 12))

    # 3.2 Curadores com foto (evitando 'default.jpg')
    usuarios_reais = Usuario.query.filter(
        Usuario.foto_perfil != None,
        Usuario.foto_perfil != 'default.jpg',
        Usuario.active == True,
        Usuario.nivel_acesso >= 10
    ).order_by(func.random()).limit(12).all()

    # 3.3 Locais ativos e verificados (Destaques - Top 10)
    locais_reais_ativos = database.session.query(
        Local,
        func.count(VinculoUsuarioLocal.id).label('seguidores_count')
    ) \
        .select_from(Local) \
        .outerjoin(VinculoUsuarioLocal, Local.id == VinculoUsuarioLocal.local_id) \
        .outerjoin(Usuario, VinculoUsuarioLocal.usuario_id == Usuario.id) \
        .filter((Usuario.nivel_acesso >= 10) | (Usuario.id == None)) \
        .group_by(Local.id) \
        .order_by(desc('seguidores_count')) \
        .limit(10) \
        .all()

    # Extraímos apenas os IDs dos locais que entraram nos destaques
    ids_ativos = [item[0].id for item in locais_reais_ativos]

    # 3.4 Locais novos (Aguardando - Sorteados e excluindo os que já estão no Top 10)
    # Usamos o filter(~Local.id.in_(ids_ativos)) para garantir a exclusão
    locais_reais_aguardando = Local.query.filter(
        Local.esta_ativo == True,
        ~Local.id.in_(ids_ativos)
    ).order_by(func.random()).limit(10).all()

    # 3.5 Tags: Buscando as 20 mais utilizadas e visíveis
    # O .filter() garante que ignoramos as ocultas
    # O .order_by() coloca as mais usadas no topo
    # O .limit(20) garante que o banco retorne apenas o volume solicitado

    tags_reais = Taxonomia.query \
        .filter_by(visivel_usuario=True) \
        .order_by(Taxonomia.contagem_uso.desc()) \
        .limit(20) \
        .all()

    # NOTA: O resultado virá como (objeto_taxonomia, total_uso)

    # 1. Coletar IDs das tags presentes nas postagens da vitrine
    ids_tags_na_vitrine = {tag.id for pub in posts_aleatorios if pub.tags for tag in pub.tags}

    # 2. Lógica do Anúncio (Motor Polimórfico na origem)
    anuncio_vitrine = None
    if ids_tags_na_vitrine:
        anuncio_vitrine = LocalAnuncio.query.join(Taxonomia, LocalAnuncio.taxonomia_id == Taxonomia.id) \
            .filter(
            Taxonomia.id.in_(ids_tags_na_vitrine),
            LocalAnuncio.url_flyer != None,
            LocalAnuncio.status == 'ativo'
        ).order_by(func.random()).first()

    # 3. Retornar o objeto original do banco
    return render_template(
        'index.html',
        publicacoes_aleatorias=posts_aleatorios,
        usuarios_reais=usuarios_reais,
        locais_reais_ativos=locais_reais_ativos,
        anuncio_vitrine=anuncio_vitrine,  # Passamos o objeto puro
        locais_reais_aguardando=locais_reais_aguardando,
        tags_reais=tags_reais
    )


@current_app.route('/editar_perfil', methods=['POST'])
@login_required
def editar_perfil():
    if request.method == 'POST':
        try:
            from feedin.models import Perfil
            perfil_obj = Perfil.query.filter_by(id_usuario=current_user.id).first()

            if not perfil_obj:
                perfil_obj = Perfil(id_usuario=current_user.id)
                database.session.add(perfil_obj)

            # 1. CAPTURA DOS DADOS (Alinhado com os inputs do seu HTML)
            nome_completo = request.form.get('nome_completo', '').strip()
            data_nascimento = request.form.get('data_nascimento', '').strip()
            cidade_natal = request.form.get('cidade_natal', '').strip()
            biografia = request.form.get('biografia', '').strip()

            # Captura opcional (caso o Estado Civil esteja em outra tela/aba no futuro)
            id_civ = request.form.get('estado_civil') or request.form.get('id_estado_civil')

            # VALIDAÇÃO FLEXÍVEL: Checa apenas os campos que realmente existem neste formulário
            if not cidade_natal or not biografia or not nome_completo:
                print(f"⚠️ [MÍDIA PERFIL] Falha: Nome={nome_completo}, Cidade={cidade_natal}, Bio={biografia}")
                flash("Por favor, preencha o Nome Completo, Cidade Natal e sua História.", "warning")
                return redirect(url_for('configuracoes', aba='perfil'))

            # 2. GRAVAÇÃO CORRETA NO MODEL DO PERFIL
            perfil_obj.nome_completo = nome_completo
            perfil_obj.cidade_natal = cidade_natal
            perfil_obj.biografia = biografia

            # Tratamento da data de nascimento se preenchida
            if data_nascimento:
                try:
                    from datetime import datetime
                    perfil_obj.data_nascimento = datetime.strptime(data_nascimento, '%Y-%m-%d').date()
                except Exception as e_date:
                    print(f"⚠️ Erro na conversão de data: {e_date}")

            # Persiste o Estado Civil de forma segura APENAS se ele vier no request
            if id_civ:
                if hasattr(perfil_obj, 'id_estado_civil'):
                    perfil_obj.id_estado_civil = int(id_civ)
                else:
                    perfil_obj.estado_civil = int(id_civ)

            # =================================================================
            # PROCESSAMENTO DA FOTO DE PERFIL
            # =================================================================
            file = request.files.get('foto_perfil')

            if file and file.filename != '':
                nome_da_foto_para_deletar = current_user.foto_perfil
                novo_nome = salvar_imagem(file)

                if novo_nome:
                    current_user.foto_perfil = novo_nome
                    print(f"📸 DEBUG [editar_perfil]: Foto atualizada para: {novo_nome}")

                    if nome_da_foto_para_deletar and \
                            nome_da_foto_para_deletar != 'default.jpg' and \
                            nome_da_foto_para_deletar != novo_nome:

                        import os
                        from flask import current_app
                        pasta_fotos = os.path.join(current_app.root_path, 'static', 'fotos_perfil')
                        caminho_completo_antigo = os.path.join(pasta_fotos, nome_da_foto_para_deletar)

                        if os.path.exists(caminho_completo_antigo):
                            try:
                                os.remove(caminho_completo_antigo)
                            except Exception as e:
                                print(f"⚠️ Erro ao deletar foto antiga: {e}")

            promovido_agora = False
            if current_user.nivel_acesso < 10:
                sucesso_nivel, msg_nivel = processar_mudanca_nivel(
                    current_user,
                    10,
                    executor=None
                )
                if sucesso_nivel:
                    promovido_agora = True
                else:
                    print(f"⚠️ Aviso ao promover nível do usuário {current_user.id}: {msg_nivel}")

            # 3. COMMIT ÚNICO E ATÔMICO
            database.session.commit()

            if promovido_agora:
                flash(
                    "Perfil concluído e acesso liberado! 🎉 Apelidos, preferências e demais detalhes podem ser adicionados ou ajustados quando quiser na edição do perfil.",
                    "success"
                )
            else:
                flash("Seus dados de perfil foram atualizados com sucesso! 🎉", "success")

        except Exception as e:
            import traceback
            traceback.print_exc()  # Isso vai imprimir o erro completo no console do Gunicorn
            current_app.logger.error(f"Erro ao processar imagem de perfil: {str(e)}")
            return None

        return redirect(url_for('configuracoes', aba='perfil'))

    return redirect(url_for('configuracoes', aba='perfil'))


@current_app.route("/upload_foto_perfil", methods=['POST'])
@login_required
def upload_foto_perfil():
    arquivo = request.files.get('foto_perfil')

    if arquivo:
        nome_processado = salvar_imagem_modulo(arquivo, 'perfil', current_user.id)

        if nome_processado:
            nome_arquivo = os.path.basename(nome_processado)
            foto_antiga = current_user.foto_perfil

            if foto_antiga and foto_antiga not in ('default.jpg', nome_arquivo):
                caminho_antigo = os.path.join(current_app.root_path, 'static', 'fotos_perfil', foto_antiga)
                if os.path.exists(caminho_antigo):
                    try:
                        os.remove(caminho_antigo)
                    except Exception as e:
                        print(f"Aviso: Falha ao remover foto de perfil antiga: {e}")

            current_user.foto_perfil = nome_arquivo
            database.session.commit()

            return jsonify({"status": "success", "url": nome_arquivo}), 200

    return jsonify({"status": "error", "message": "Falha ao processar imagem de perfil"}), 400


@current_app.route("/upload_capa", methods=['POST'])
@login_required
def upload_capa():
    arquivo = request.files.get('foto_capa')

    if not arquivo or not arquivo.filename:
        return jsonify({"status": "error", "message": "Nenhum arquivo enviado"}), 400

    try:
        # Diretório físico definitivo na raiz static/uploads/capas
        diretorio_destino = os.path.join(current_app.root_path, 'static', 'uploads', 'capas')
        os.makedirs(diretorio_destino, exist_ok=True)

        # Processamento direto com Pillow (mesmo padrão de otimização do sistema)
        img = Image.open(arquivo)
        img = ImageOps.exif_transpose(img)

        if img.mode in ('RGBA', 'LA') or (img.mode == 'P' and 'transparency' in img.info):
            img = img.convert('RGBA')
        elif img.mode != 'RGB':
            img = img.convert('RGB')

        # Redimensionamento padrão para capas mantendo aspect ratio
        img.thumbnail((1200, 600), Image.Resampling.LANCZOS)

        codigo_hash = uuid.uuid4().hex[:8]
        nome_arquivo = f"capa_{current_user.id}_{codigo_hash}.webp"
        caminho_completo = os.path.join(diretorio_destino, nome_arquivo)

        # Salva otimizado em WebP
        img.save(caminho_completo, 'WEBP', quality=85, optimize=True)

        # Nome limpo para persistência no banco
        nome_processado = nome_arquivo

        if not current_user.perfil:
            novo_perfil = Perfil(id_usuario=current_user.id)
            database.session.add(novo_perfil)
            database.session.flush()

        # Remove a capa antiga se houver (tratando eventuais resíduos de caminhos salvos)
        capa_antiga = current_user.perfil.url_capa
        if capa_antiga and capa_antiga != 'default_capa.jpg':
            nome_antigo_limpo = os.path.basename(capa_antiga)
            caminho_antigo = os.path.join(diretorio_destino, nome_antigo_limpo)
            if os.path.exists(caminho_antigo):
                try:
                    os.remove(caminho_antigo)
                except Exception as e:
                    current_app.logger.warning(f"Falha ao deletar capa antiga: {e}")

        current_user.perfil.url_capa = nome_processado
        database.session.commit()

        return jsonify({"status": "success", "url": nome_processado}), 200

    except Exception as e:
        current_app.logger.exception(f"[ERRO UPLOAD CAPA] Falha ao processar capa do usuário {current_user.id}: {e}")
        return jsonify({"status": "error", "message": "Erro interno ao processar imagem"}), 500


from feedin.utils import preparar_entrada_modulo  # Importa do ponto unificado


@current_app.route('/dashboard/core')
@preparar_entrada_modulo(slug_modulo='core', rota_destino='/dashboard/core')
@login_required
def dashboard():
    # Engloba TODA a execução da rota para impedir o interceptador de barrar a tela
    with database.session.no_autoflush:

        # =========================================================================
        # 🎯 INJEÇÃO CIRÚRGICA CORRIGIDA: PERSISTÊNCIA DA VISIBILIDADE DO HUB
        # =========================================================================
        # 1. Se veio do hub com o parâmetro na URL, crava a sessão como ativa
        if request.args.get('origem') == 'hub':
            session['navegacao_via_hub'] = True

        # 2. Se a sessão NÃO existe e ele acessou direto sem parâmetro, garante que tá limpa
        elif 'navegacao_via_hub' not in session:
            session.pop('navegacao_via_hub', None)
        # =========================================================================

        # =========================================================================
        # 🎯 INJEÇÃO DO DESPACHO DE RETORNO DO HUB (PARTE 1)
        # =========================================================================
        # Recupera qual era a rota real que o usuário tentou acessar antes do login
        proximo_passo = session.get('next_url', '/dashboard/core')

        # --- 1. INICIALIZAÇÃO UNIVERSAL ---
        aba_solicitada = request.args.get('aba')
        atividades_recentes, meus_grupos = [], []
        convites_pendentes, meus_amigos = [], []
        total_pendentes = 0
        enviados_pendentes = []
        locais_populares = []
        total_conexoes = 0
        lista_sugestoes = []

        # --- 2. COLETA DE DADOS INICIAIS ---
        perfil_usuario = current_user.perfil
        memorias_usuario = VinculoUsuarioLocal.query.filter_by(usuario_id=current_user.id).all()
        contagem_memorias = len(memorias_usuario)
        contagem_preferencias = current_user.interesses.count()
        epocas_todas = Epoca.query.order_by(Epoca.ordem_cronologica.asc()).all()

        categorias = Taxonomia.query.filter(~Taxonomia.contextos.any()).order_by(Taxonomia.nome).all()
        minhas_prefs_ids = [p.id for p in current_user.interesses]

        prefs_atuais_data = [
            {
                "id": p.id,
                "nome": p.nome,
                "contagem": p.contagem_uso or 0,
                'v_usu': bool(p.visivel_usuario),
                'v_neg': bool(p.visivel_negocio),
                "tipo": "empresa" if any(c.visivel_negocio for c in p.contextos) else "pessoa"
            } for p in current_user.interesses
        ]

        onboarding_completo = (
                perfil_usuario is not None and
                perfil_usuario.nome_completo is not None and
                contagem_memorias >= 1 and
                contagem_preferencias >= 10
        )

        # =========================================================================
        # 🎯 INJEÇÃO DO DESPACHO DE RETORNO DO HUB (PARTE 2 - CONDICIONAL)
        # =========================================================================
        # Se o usuário veio pelo HUB e já é qualificado ou Admin, despacha direto
        # para o destino final sem reavaliar as abas locais da timeline.
        if (onboarding_completo or current_user.nivel_acesso >= 10) and proximo_passo != '/dashboard/core':
            # Evita loops: limpa a variável para os próximos cliques de navegação interna
            session['next_url'] = '/dashboard/core'
            return redirect(proximo_passo)

        # --- 3. LÓGICA DE DIRECIONAMENTO (Mantém seu fluxo padrão se for onboarding) ---
        if current_user.nivel_acesso >= 10:
            aba = aba_solicitada if aba_solicitada else 'feed'
        else:
            if not perfil_usuario or not perfil_usuario.nome_completo:
                aba = 'perfil'
            elif contagem_memorias < 1:
                aba = 'memorias'
            elif contagem_preferencias < 10:
                aba = 'preferencias'
            else:
                aba = 'perfil'

        # --- 4. FLUXO DE DADOS DE ABAS ---
        if onboarding_completo or current_user.nivel_acesso >= 10:
            meus_grupos = MembroGrupo.query.filter_by(id_usuario=current_user.id).all()
            convites_pendentes = Conexoes.query.filter_by(id_destinatario=current_user.id, status='pendente').all()
            total_pendentes = len(convites_pendentes)

            enviados_pendentes = Conexoes.query.filter_by(
                id_remetente=current_user.id,
                status='pendente'
            ).order_by(Conexoes.data_solicitacao.desc()).all()

            if aba == 'feed':
                atividades_normais = obter_atividades_feed(current_user)

                alertas_confirmacao = Notificacao.query.filter_by(
                    id_usuario_destino=current_user.id,
                    tipo='marcacao',
                    lida=False
                ).order_by(Notificacao.data_criacao.desc()).all()

                atividades_recentes = alertas_confirmacao + atividades_normais

                # =========================================================================
                # 🎯 INJEÇÃO CIRÚRGICA: CAPTURAR AMIGOS ANIVERSARIANTES DE HOJE
                # =========================================================================
                atividades_aniversario = []
                conexoes_ativas = Conexoes.query.filter(
                    (Conexoes.status == 'aceito') &
                    ((Conexoes.id_remetente == current_user.id) | (Conexoes.id_destinatario == current_user.id))
                ).all()

                amigos_ids = [cx.id_destinatario if cx.id_remetente == current_user.id else cx.id_remetente for cx in
                              conexoes_ativas]

                if amigos_ids:
                    hoje = datetime.now().date()
                    amigos = Usuario.query.filter(Usuario.id.in_(amigos_ids)).all()
                    for amigo in amigos:
                        if amigo.perfil and amigo.perfil.data_nascimento:
                            try:
                                nasc_este_ano = amigo.perfil.data_nascimento.replace(year=hoje.year)
                            except ValueError:
                                nasc_este_ano = amigo.perfil.data_nascimento.replace(year=hoje.year, day=28)

                            if nasc_este_ano == hoje:
                                atividades_aniversario.append({
                                    'id': f"niver-{amigo.id}",
                                    'tipo_customizado': 'aniversario',
                                    'amigo_objeto': amigo,
                                    'id_conexao': None,
                                    'dados_conexao': None,
                                    'dados_marcacao': None,
                                    'anuncio': None
                                })

                # Adiciona os aniversariantes perfeitamente no topo absoluto da timeline
                atividades_recentes = atividades_aniversario + atividades_recentes
                # =========================================================================

                proximo_gatilho = random.randint(1, 4)
                contador_respiro = 0

                for atividade in atividades_recentes:
                    if isinstance(atividade, dict) and atividade.get('tipo_customizado') == 'aniversario':
                        continue

                    contador_respiro += 1
                    if contador_respiro >= proximo_gatilho:
                        atividade.anuncio = obter_publicidade_contextual(atividade)
                        if atividade.anuncio:
                            contador_respiro = 0
                            proximo_gatilho = random.randint(1, 6)
                    else:
                        atividade.anuncio = None

                lista_sugestoes = obter_sugestoes_carrossel(current_user)

            if aba == 'conexoes':
                conexoes_aceitas = Conexoes.query.filter(
                    ((Conexoes.id_remetente == current_user.id) | (Conexoes.id_destinatario == current_user.id)),
                    (Conexoes.status == 'aceito')
                ).all()

                meus_locais_ids = [m.local_id for m in memorias_usuario]

                for c in conexoes_aceitas:
                    amigo = c.destinatario if c.id_remetente == current_user.id else c.remetente
                    amigo.total_prefs_comum = len([t for t in amigo.interesses if t.id in minhas_prefs_ids])
                    locais_amigo = [m.local_id for m in VinculoUsuarioLocal.query.filter_by(usuario_id=amigo.id).all()]
                    amigo.total_locais_comum = len(set(meus_locais_ids) & set(locais_amigo))
                    amigo.data_conexao = c.data_aceite.strftime('%m/%Y') if c.data_aceite else "Recente"
                    meus_amigos.append(amigo)

                total_conexoes = len(meus_amigos)
                lista_sugestoes = obter_todas_sugestoes_aba(current_user)

            if aba != 'conexoes':
                total_conexoes = Conexoes.query.filter(
                    ((Conexoes.id_remetente == current_user.id) | (Conexoes.id_destinatario == current_user.id)),
                    (Conexoes.status == 'aceito')
                ).count()

            if aba == 'locais':
                locais_populares = database.session.query(
                    Local,
                    func.count(VinculoUsuarioLocal.id).label('total')
                ).join(VinculoUsuarioLocal, Local.id == VinculoUsuarioLocal.local_id) \
                    .group_by(Local.id) \
                    .having(func.count(VinculoUsuarioLocal.id) > 0) \
                    .order_by(func.count(VinculoUsuarioLocal.id).desc(), Local.nome.asc()) \
                    .all()

        publicacoes_banco = Publicacao.query.order_by(Publicacao.data_cadastro.desc()).all()
        for pub in publicacoes_banco:
            pub.anuncio = obter_publicidade_contextual(pub)

        # --- 5. FORMULÁRIOS UNIVERSAIS ---
        form_p = FormPerfil(obj=perfil_usuario)
        form_a = FormApelido()
        form_convite = FormConvite()
        lista_de_convites = current_user.convites_enviados_whats

        try:
            form_p.genero.choices = [(g.id, g.genero) for g in Generos.query.all()]
            form_p.estado_civil.choices = [(e.id, e.estado_civil) for e in EstadoCivil.query.all()]
        except Exception:
            form_p.genero.choices = []
            form_p.estado_civil.choices = []

        link_convite = f"{request.host_url.rstrip('/')}/convite/{current_user.id}"

        qr = qrcode.QRCode(version=1, box_size=10, border=1)
        qr.add_data(link_convite)
        qr.make(fit=True)

        img = qr.make_image(fill_color="#111827", back_color="white")

        output = io.BytesIO()
        img.save(output, format='PNG')
        qr_code_base64 = base64.b64encode(output.getvalue()).decode('utf-8')
        qrcode_url = f"data:image/png;base64,{qr_code_base64}"

        # --- 6. RETORNO DA VIEW ---
        return render_template("homepage.html",
                               aba=aba,
                               perfil=perfil_usuario,
                               contagem_memorias=contagem_memorias,
                               contagem_preferencias=contagem_preferencias,
                               memorias_usuario=memorias_usuario,
                               sugestoes=lista_sugestoes,
                               atividades_recentes=atividades_recentes,
                               meus_grupos=meus_grupos,
                               convites=convites_pendentes,
                               enviados_pendentes=enviados_pendentes,
                               meus_amigos=meus_amigos,
                               total_pendentes=total_pendentes,
                               total_conexoes=total_conexoes,
                               form=form_p,
                               form_apelido=form_a,
                               form_convite=form_convite,
                               usuario=current_user,
                               categorias=categorias,
                               minhas_prefs_ids=minhas_prefs_ids,
                               epocas_todas=epocas_todas,
                               locais_populares=locais_populares,
                               lista_de_convites=lista_de_convites,
                               publicacoes=publicacoes_banco,
                               minhas_prefs_json=json.dumps(prefs_atuais_data),
                               qrcode_url=qrcode_url,
                               link_convite=link_convite)


@current_app.route('/promover_pioneiro/<int:usuario_id>')
@login_required
def promover_pioneiro(usuario_id):
    # 1. Barreira de Segurança: Apenas superadmins (9999) prosseguem
    if current_user.nivel_acesso < 9999:
        flash('Acesso negado. Você não tem permissão para esta ação.', 'danger')
        return redirect(url_for('dashboard'))

    # Busca o usuário que receberá a honraria
    usuario_alvo = Usuario.query.get_or_404(usuario_id)

    # 2. Proteção de Idempotência: Evita reprocessar quem já possui o título
    if usuario_alvo.is_pioneiro:
        flash(f'O usuário {usuario_alvo.username} já possui o título de Pioneiro.', 'info')
        return redirect(url_for('admin_sistema'))

    try:
        from feedin.models import Selo, UsuarioSelo, AtividadeLocal  # Ajuste os imports conforme seu app
        from datetime import datetime, timezone

        # Atribui o status no perfil do usuário
        usuario_alvo.is_pioneiro = True

        # =================================================================
        # DISPARO DA ROTINA DE SELEÇÃO: VÍNCULO DO SELO HISTÓRICO
        # =================================================================
        # Buscamos a entidade do Selo de Pioneiro pelo código ou referência única
        selo_pioneiro = Selo.query.filter_by(codigo_interno='pioneiro').first()

        if selo_pioneiro:
            # Verifica se por algum motivo ele já tinha o selo (blindagem extra)
            ja_tem_selo = UsuarioSelo.query.filter_by(
                id_usuario=usuario_alvo.id,
                id_selo=selo_pioneiro.id
            ).first()

            if not ja_tem_selo:
                # Concede a medalha/selo na carteira de conquistas do usuário
                novo_usuario_selo = UsuarioSelo(
                    id_usuario=usuario_alvo.id,
                    id_selo=selo_pioneiro.id,
                    data_conquista=datetime.now(timezone.utc),
                    atribuido_por_admin=True  # Rastreabilidade da concessão manual
                )
                database.session.add(novo_usuario_selo)

                print(f"🏅 [Rotina de Sele] Selo '{selo_pioneiro.nome}' vinculado ao usuário {usuario_alvo.username}")
        else:
            print("⚠️ Alerta: O selo com código 'PIONEIRO_FUNDADOR' não foi localizado no banco de dados.")
        # =================================================================

        # Executa todas as alterações de uma vez de forma atômica
        database.session.commit()
        flash(f'Usuário {usuario_alvo.username} agora é um Pioneiro e suas conquistas foram atualizadas!', 'success')

    except Exception as e:
        database.session.rollback()
        flash('Erro técnico ao processar promoção e rotinas de selos. Operação cancelada.', 'danger')
        print(f"❌ ERRO CRÍTICO NA PROMOÇÃO DE PIONEIRO MANUAL: {e}")
        import traceback
        traceback.print_exc()

    return redirect(url_for('admin_sistema'))

def apenas_pioneiros(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        # O current_user.is_pioneiro usa a lógica que criamos no models.py
        if not current_user.is_authenticated or not current_user.is_pioneiro:
            abort(403, description="Recurso exclusivo para os Pioneiros do FeedIn.")
        return f(*args, **kwargs)
    return decorated_function


@current_app.route('/buscar_locais')
@login_required
def buscar_locais():
    termo = request.args.get('q', '').strip()
    if len(termo) < 2: return jsonify([])

    try:
        # 🎯 REGRA DEFINITIVA: Traz tudo, exceto o que for explicitamente 'bloqueado'
        locais = Local.query.filter(
            Local.nome.ilike(f'%{termo}%'),
            Local.status_operacional != 'bloqueado'
        ).limit(10).all()

        resultado = []
        for l in locais:
            # O selo visual vai apenas para a info de apoio
            selo = " [MEMÓRIA HISTÓRICA]" if not l.esta_ativo else ""

            info_local = f"{l.bairro}, {l.cidade}" if l.bairro and l.cidade \
                else (l.cidade or l.bairro or "Localização preservada")

            resultado.append({
                'id': l.id,
                'nome': l.nome,  # Nome puro para evitar erro de 'Not Found'
                'info_exibicao': f"{selo} em {info_local} (ID: {l.id})"
            })
        return jsonify(resultado)
    except Exception as e:
        print(f"Erro: {e}")
        return jsonify([]), 500


@current_app.route('/api/buscar-interesses-onboarding')
@login_required
def buscar_interesses_onboarding():
    try:
        termo = request.args.get('q', '').strip()
        if len(termo) < 2: return jsonify([])

        sugestoes = Taxonomia.query.filter(
            Taxonomia.nome.ilike(f'%{termo}%'),
            Taxonomia.visivel_usuario == True
        ).limit(15).all()

        lista_final = []
        for t in sugestoes:
            # Respeitando a hierarquia multifacetada da sua Model
            pais = t.contextos
            pai_direto = pais[0] if pais else None

            lista_final.append({
                'id': t.id,
                'nome': t.nome,
                'v_usu': bool(t.visivel_usuario),
                'v_neg': bool(t.visivel_negocio),
                'contagem': t.contagem_uso or 0,
                'id_pai': pai_direto.id if pai_direto else None,
                'categoria_pai': pai_direto.nome if pai_direto else (t.categoria or 'Geral')
            })
        return jsonify(lista_final)
    except Exception as e:
        print(f"DEBUG API BUSCA: {str(e)}")
        return jsonify([]), 200


@current_app.route('/api/dashboard/taxonomia/adicionar', methods=['POST'])
@login_required
def adicionar_taxonomia_dashboard():
    dados = request.get_json()
    item = Taxonomia.query.get_or_404(dados['id'])

    # Adiciona o item se não existir
    if item not in current_user.interesses:
        current_user.interesses.append(item)

        # Lógica Pai x Filho usando a sua relação 'contextos'
        # Se este item é um 'filho', garantimos que o 'contexto' (pai) também suba
        for pai in item.contextos:
            if pai not in current_user.interesses:
                current_user.interesses.append(pai)

        database.session.commit()
    return jsonify({"status": "Estrela adicionada"}), 201


@current_app.route('/api/dashboard/taxonomia/remover/<int:id>', methods=['DELETE'])
@login_required
def remover_taxonomia_dashboard(id):
    # Trava de segurança: Mínimo de 5
    if current_user.interesses.count() <= 5:
        return jsonify({"error": "Mínimo necessário atingido"}), 400

    item = Taxonomia.query.get_or_404(id)
    current_user.interesses.remove(item)
    database.session.commit()
    return '', 204


@current_app.route('/finalizar_onboarding_local', methods=['POST'])
@login_required
def finalizar_onboarding_local():
    # 1. PROCESSAMENTO DA TEIA (Vínculo de Convite)
    # Não promovemos mais aqui, apenas verificamos se há um "Pai" (quem convidou)

    whatsapp_user = re.sub(r'\D', '', current_user.perfil.whatsapp or "")

    if whatsapp_user:
        # Busca se existe um convite para este número que ainda não foi processado
        convite = Convite.query.filter_by(
            whatsapp_destino=whatsapp_user,
            status_onboarding=False
        ).first()

        if convite:
            try:
                # Montamos o contexto (ex: local_15) salvo no convite
                contexto_string = f"{convite.tipo_vinculo}_{convite.id_referencia}"

                # Criamos a conexão entre o novo usuário e quem o convidou
                # IMPORTANTE: Aqui você cria o vínculo, mas o selo de pioneiro
                # só virá quando o check_pioneiro_status rodar lá no nível 10.
                estabelecer_vinculo_pioneiro(current_user.id, convite.id_remetente, contexto_string)

                # Vinculamos o convite ao ID do usuário para o histórico
                convite.id_destinatario = current_user.id

                # O status_onboarding continua False?
                # Sugestão: Mantenha False aqui e só mude para True na rota de GOSTOS,
                # que é quando ele vira nível 10 de verdade.

                database.session.commit()
                print(f"Teia processada: {current_user.username} vinculado a ID {convite.id_remetente}")

            except Exception as e:
                database.session.rollback()
                print(f"Erro silencioso ao processar Teia: {e}")

    # 2. VERIFICAÇÃO DE FLUXO (Onde ele vai agora?)
    meus_locais = VinculoUsuarioLocal.query.filter_by(usuario_id=current_user.id).count()

    # Se ele não cadastrou nenhum local, forçamos ele a voltar (Segurança)
    if meus_locais == 0:
        flash("Para continuar, registre pelo menos um local que faça parte da sua história.", "info")
        return redirect(url_for('dashboard', aba='perfil'))

    # Se ele já tem locais, o próximo passo OBRIGATÓRIO são os Interesses (Gostos)
    # para aí sim atingir o Nível 10.
    flash("Locais registrados! Agora, selecione seus interesses para liberar seu selo de Pioneiro.", "success")
    return redirect(url_for('dashboard', aba='preferencias'))


@current_app.route("/finalizar-onboarding_gostos", methods=['POST'])
@login_required
def finalizar_onboarding_gostos():
    # 1. Captura os dados brutos do formulário (enviados pelo seu JS)
    ids_existentes = request.form.get('preferencias_ids')  # Ex: "1,4,12"
    nomes_novos = request.form.get('novos_termos')  # Ex: "Samba, TI, Churrasco"

    # 2. Converte as strings em listas (removendo vazios)
    lista_ids = [int(i) for i in ids_existentes.split(',') if i] if ids_existentes else []
    lista_novos = [n.strip() for n in nomes_novos.split(',') if n] if nomes_novos else []

    total_selecionado = len(lista_ids) + len(lista_novos)
    usuario = current_user

    # Validação de segurança: o usuário precisa de 10 itens
    if total_selecionado < 10:
        flash(f"Você selecionou {total_selecionado} interesses. Precisamos de pelo menos 10 para o selo de Pioneiro.",
              "warning")
        return redirect(url_for('dashboard', aba='preferencias'))

    try:
        perfil = current_user.perfil
        # Limpamos para evitar duplicidades caso ele tente editar antes de finalizar
        perfil.gostos = []

        # LÓGICA A: Processar IDs que já existem no seu banco
        for id_pref in lista_ids:
            pref = Taxonomia.query.get(id_pref)
            if pref:
                perfil.gostos.append(pref)
                # Incrementa o contador global de uso dessa taxonomia
                pref.contagem_uso = (pref.contagem_uso or 0) + 1

        # LÓGICA B: Processar novos termos sugeridos pelo usuário
        for nome in lista_novos:
            nome_formatado = nome.title().strip()

            # Verifica se alguém já sugeriu esse nome antes para não duplicar na Taxonomia
            existente = Taxonomia.query.filter_by(nome=nome_formatado).first()

            if existente:
                pref_para_vincular = existente
                existente.contagem_uso = (existente.contagem_uso or 0) + 1
            else:
                # Se for inédito, cria com status "Pendente" para sua moderação posterior
                pref_para_vincular = Taxonomia(
                    nome=nome_formatado,
                    status="Pendente",
                    contagem_uso=1,
                    visivel_usuario=True,
                    visivel_negocio=True
                )
                database.session.add(pref_para_vincular)
                # O flush garante que o objeto ganhe um ID antes de salvarmos o relacionamento
                database.session.flush()

            perfil.gostos.append(pref_para_vincular)

        # GATILHO UNIFICADO: Registra o acesso nativo ao Core na tabela universal e consolida órfãos
        identidade = IdentidadeCivil.query.filter_by(usuario_id=usuario.id).first()

        if identidade and identidade.cpf_hash:
            hash_do_usuario = identidade.cpf_hash

            # 1️⃣ VARREDURA E CONSOLIDAÇÃO DE VÍNCULOS PRÉ-EXISTENTES (Módulos externos acessados antes)
            vinculos_existentes = ModVinculoModulo.query.filter_by(cpf_hash=hash_do_usuario).all()

            if vinculos_existentes:
                for vinculo in vinculos_existentes:
                    if not vinculo.email_customizado:
                        vinculo.email_customizado = usuario.email
                    print(
                        f"🔗 [UNIFICAÇÃO] Vínculo do módulo '{vinculo.modulo_slug}' consolidado para o usuário Core ID: {usuario.id}")

            # 2️⃣ VERIFICA SE O VÍNCULO NATIVO DO CORE JÁ EXISTE
            vinculo_core_existente = ModVinculoModulo.query.filter_by(
                cpf_hash=hash_do_usuario,
                modulo_slug='core'
            ).first()

            # 3️⃣ CRIA O VÍNCULO NATIVO DO CORE: Se não existir, insere na tabela universal
            if not vinculo_core_existente:
                novo_vinculo = ModVinculoModulo(
                    cpf_hash=hash_do_usuario,
                    modulo_slug='core',
                    local_id=None,  # Core é global
                    email_customizado=usuario.email,
                    ativo=True
                )
                database.session.add(novo_vinculo)
                print(
                    f"✅ [ONBOARDING] Sucesso! Vínculo unificado ao 'core' registrado para o CPF Hash: {hash_do_usuario[:8]}")

            database.session.commit()
        else:
            print(
                f"⚠️ [ONBOARDING] Alerta: Usuário {usuario.id} concluiu o onboarding, mas nenhum registro de Identidade Civil foi encontrado!")

        # 3. FINALIZAÇÃO DO PIONEIRO E PROMOÇÃO
        # Agora que salvamos os gostos, promovemos o nível de acesso
        current_user.onboarding_concluido = True
        sucesso, mensagem = processar_mudanca_nivel(current_user, 10)
        if sucesso:
            database.session.commit()

        flash("Parabéns! Seu perfil está completo e seu acesso foi liberado.", "success")

        # Redireciona para o Feed (que agora carregará a Dashboard por ser Nível 10)
        return redirect(url_for('dashboard', aba='feed'))

    except Exception as e:
        database.session.rollback()
        print(f"Erro Crítico no Onboarding de Gostos: {e}")
        flash("Houve um erro técnico ao salvar suas preferências. Por favor, tente novamente.", "danger")
        return redirect(url_for('dashboard', aba='preferencias'))


@current_app.route("/processar-adicao-grupo", methods=['POST'])
@login_required
def adicionar_grupo():
    # 🛠️ Inclusão da Model Epoca nos imports
    from feedin.models import Local, VinculoUsuarioLocal, AtividadeLocal, GrupoSocial, MembroGrupo, Epoca
    from sqlalchemy import func

    # 1. Captura de dados do formulário
    nome_input = request.form.get("nome", "").strip()
    logradouro_input = request.form.get("logradouro")
    bairro_input = request.form.get("bairro")
    cidade_input = request.form.get("localizacao") or request.form.get("cidade")
    estado_input = request.form.get("estado", "SP")
    esta_ativo_input = request.form.get("esta_ativo") == "1"

    # Dados da interação
    periodo_input = request.form.get("periodo")
    experiencia_input = request.form.get("experiencia_usuario")

    origem = request.referrer or url_for('get_perfil', id_usuario=current_user.id)

    if not nome_input or not cidade_input:
        flash("Nome do local e Cidade são obrigatórios.", "warning")
        return redirect(origem)

    try:
        # =========================================================================
        # ⏱️ 🚀 MOTOR TEMPORAL: TRATAMENTO DA ÉPOCA SOBERANA
        # =========================================================================
        # Busca a época que está marcada como vigente no Core (Ex: Anos 2020 (Atual))
        epoca_vigente = Epoca.query.filter_by(eh_vigente=True).first()
        nome_epoca_padrao = epoca_vigente.nome_exibicao if epoca_vigente else "Época Atual"

        # Se o formulário não enviou um período específico, usamos a época vigente do Core
        if not periodo_input:
            periodo_input = nome_epoca_padrao

        # Se não houver relato do usuário, contextualizamos com a época
        if not experiencia_input:
            experiencia_input = f"Frequenta desde {nome_epoca_padrao}"
        # =========================================================================

        # 2. Local (Busca ou Cria)
        local = Local.query.filter(
            func.lower(Local.nome) == nome_input.lower(),
            func.lower(Local.cidade) == cidade_input.lower()
        ).first()

        if not local:
            local = Local(
                nome=nome_input,
                logradouro=logradouro_input,
                bairro=bairro_input,
                cidade=cidade_input,
                estado=estado_input,
                esta_ativo=esta_ativo_input,
                id_indicador=current_user.id
            )
            database.session.add(local)
            database.session.flush()

        # 3. VinculoUsuarioLocal (Seguidor no Core com o carimbo do tempo dinâmico)
        vinculo_core = VinculoUsuarioLocal.query.filter_by(
            usuario_id=current_user.id,
            local_id=local.id
        ).first()

        if not vinculo_core:
            vinculo_core = VinculoUsuarioLocal(
                usuario_id=current_user.id,
                local_id=local.id,
                experiencia=experiencia_input  # Armazena o contexto dinâmico da época
            )
            database.session.add(vinculo_core)
        else:
            vinculo_core.experiencia = experiencia_input

        # 4. Grupo Social (A Memória baseada no período da tabela de Épocas)
        grupo = GrupoSocial.query.filter_by(id_local=local.id, periodo_referencia=periodo_input).first()
        if not grupo:
            grupo = GrupoSocial(id_local=local.id, periodo_referencia=periodo_input)
            database.session.add(grupo)
            database.session.flush()

        # 5. MembroGrupo (Vínculo na tabela relacional de membros)
        vinculo_membro = MembroGrupo.query.filter_by(id_usuario=current_user.id, id_grupo=grupo.id).first()

        if not vinculo_membro:
            novo_vinculo_membro = MembroGrupo(
                id_usuario=current_user.id,
                id_grupo=grupo.id,
                id_local=local.id
            )
            database.session.add(novo_vinculo_membro)

            # 6. Histórico na Linha do Tempo (AtividadeLocal)
            nova_atividade = AtividadeLocal(
                id_criador=current_user.id,
                id_local=local.id,
                nome=f"Memória em {local.nome}",
                periodo_estimado=periodo_input,
                descricao=experiencia_input,
                data_criacao=datetime.now(timezone.utc)
            )
            database.session.add(nova_atividade)

        database.session.commit()
        flash(f"Sua memória em '{nome_input}' foi registrada com sucesso!", "success")

    except Exception as e:
        database.session.rollback()
        print(f"Erro ao salvar com Época Soberana: {e}")
        flash(f"Erro ao salvar histórico: {str(e)}", "danger")
        return redirect(origem)

    # Lógica de Onboarding de contagem mantida
    contagem = MembroGrupo.query.filter_by(id_usuario=current_user.id).count()
    if contagem == 5:
        return redirect(url_for('cadastrar_preferencias'))

    return redirect(origem)


def pega_papel(id_usuario):
    # 1. Busca o usuário de forma segura
    usuario = Usuario.query.get(id_usuario)
    if not usuario:
        return "visitante"

    # 2. Mapeamento de Níveis (Sincronizado com sua tabela projetada)
    # A chave é o VALOR numérico do nível, o valor é o NOME do papel
    niveis = {
        0: "visitante",
        9: "logado",
        10: "usuário",
        100: "cliente",
        200: "fornecedor",
        300: "assistente",
        400: "vendedor",
        500: "caixa",
        666: "supervisor",
        777: "gerente",
        888: "diretor",
        999: "empreendedor",
       9999: "admin"
    }

    # 3. Retorna o papel correspondente ou "visitante" como fallback seguro
    return niveis.get(usuario.nivel_acesso, "visitante")


# NOVA ROTA ESTRATÉGICA
@current_app.route("/processar-adicao-local-novo", methods=['POST'])
@login_required
def adicionar_local_novo():
    nome_input = request.form.get("nome", "").strip()
    cidade_input = request.form.get("cidade", "").strip()
    estado_input = request.form.get("estado", "SP").strip().upper()
    bairro_input = request.form.get("bairro", "").strip()
    periodo_input = request.form.get("periodo_referencia", "Atualmente")

    origem = request.referrer or url_for('dashboard')

    if not nome_input or not cidade_input:
        flash("Nome e Cidade são obrigatórios.", "warning")
        return redirect(origem)

    try:
        # Busca ou Cria o Local
        local = Local.query.filter(
            func.lower(Local.nome) == nome_input.lower(),
            func.lower(Local.cidade) == cidade_input.lower()
        ).first()

        if not local:
            local = Local(
                nome=nome_input,
                cidade=cidade_input,
                estado=estado_input,
                bairro=bairro_input,
                id_indicador=current_user.id
            )
            database.session.add(local)
            database.session.flush()

        # Cria o Vínculo/Memória (usando sua lógica de VinculoUsuarioLocal ou similar)
        # Aqui você pode adaptar para criar o GrupoSocial se desejar unificar 100%
        database.session.commit()
        flash(f"'{local.nome}' foi adicionado ao mapa!", "success")
        return redirect(url_for('perfil_local', local_id=local.id))

    except Exception as e:
        database.session.rollback()
        flash("Erro ao processar novo local.", "danger")
        return redirect(origem)


@current_app.route('/seguir_local/<int:local_id>', methods=['POST'])
@login_required
def seguir_local(local_id):
    """
    Alterna (Toggle) o relacionamento entre o usuário logado e um Local (Seguir / Deixar de Seguir).

    Comportamento:
    - SE JÁ SEGUE (`VinculoUsuarioLocal` existente):
        1. Remove o registro principal em `VinculoUsuarioLocal`.
        2. Remove todas as associações temporais em `UsuarioLocalEpoca` para este usuário/local.
        3. Remove a atividade automática de entrada ("Novo seguidor: <username>") em `AtividadeLocal`,
           preservando postagens e memórias reais criadas pelo usuário.
    - SE NÃO SEGUE:
        1. Cria o registro em `VinculoUsuarioLocal`.
        2. Grava os IDs de épocas enviados via formulário (`epocas[]`) em `UsuarioLocalEpoca`.
        3. Publica o evento de novo seguidor na linha do tempo (`AtividadeLocal`).

    Returns:
        Response (JSON): {'status': 'success'|'error', 'sucesso': bool, 'message': str}
    """
    from feedin.models import Local, VinculoUsuarioLocal, AtividadeLocal, UsuarioLocalEpoca
    local = Local.query.get_or_404(local_id)

    epocas_selecionadas = request.form.getlist('epocas[]')

    vinculo = VinculoUsuarioLocal.query.filter_by(
        usuario_id=current_user.id,
        local_id=local_id
    ).first()

    try:
        if vinculo:
            # 1. REMOVE O VÍNCULO PRINCIPAL
            database.session.delete(vinculo)

            # 2. LIMPEZA HISTÓRICA: Remove todas as épocas atreladas a esse usuário e local
            UsuarioLocalEpoca.query.filter_by(
                id_usuario=current_user.id,
                id_local=local_id
            ).delete()

            # 3. REMOVE APENAS A ATIVIDADE DE ENTRADA (preserva memórias/fotos postadas)
            texto_atividade = f"Novo seguidor: {current_user.username}"
            ativ = AtividadeLocal.query.filter_by(
                id_local=local_id,
                id_criador=current_user.id,
                nome=texto_atividade
            ).first()

            if ativ:
                database.session.delete(ativ)

            database.session.commit()
            return jsonify({"status": "success", "sucesso": True, "message": "Parou de seguir e removeu épocas"})

        else:
            # 1. CRIA O VÍNCULO PRINCIPAL
            novo_vinculo = VinculoUsuarioLocal(
                usuario_id=current_user.id,
                local_id=local_id
            )
            database.session.add(novo_vinculo)

            # 2. GRAVAÇÃO MULTITEMPORAL: Associa as épocas marcadas
            for epoca_id in epocas_selecionadas:
                if str(epoca_id).isdigit():
                    novo_vinculo_epoca = UsuarioLocalEpoca(
                        id_usuario=current_user.id,
                        id_local=local_id,
                        id_epoca=int(epoca_id)
                    )
                    database.session.add(novo_vinculo_epoca)

            # 3. CRIA A ATIVIDADE DE NOVO SEGUIDOR NO FEED DO LOCAL
            nova_atividade = AtividadeLocal(
                nome=f"Novo seguidor: {current_user.username}",
                id_local=local.id,
                id_criador=current_user.id,
                descricao=f"Adicionou {local.nome} às suas memórias."
            )
            database.session.add(nova_atividade)

            database.session.commit()
            return jsonify({"status": "success", "sucesso": True, "message": "Seguindo"})

    except Exception as e:
        database.session.rollback()
        return jsonify({"status": "error", "sucesso": False, "message": str(e)}), 500


@current_app.route('/get_perfil/<int:id_usuario>', methods=['GET'])
@login_required
def get_perfil(id_usuario):
    if current_user.id != id_usuario:
        abort(403)

    database.session.refresh(current_user)
    usuario = Usuario.query.get_or_404(id_usuario)

    # 1. Busca o perfil real no banco
    perfil_usuario = database.session.query(Perfil).filter_by(id_usuario=usuario.id).first()

    # --- 2. GARANTIA EM MEMÓRIA (Sem dar commit no banco!) ---
    if not perfil_usuario:
        # Criamos o objeto apenas na memória do Python para o formulário funcionar.
        # SEM database.session.add() e SEM database.session.commit() aqui!
        perfil_usuario = Perfil(
            id_usuario=usuario.id,
            nome_completo="",
            cidade_natal="",
            biografia=""
        )

    # --- 3. CONTROLADOR DO FLUXO DE ONBOARDING ---
    solicitada = request.args.get('aba')

    if current_user.nivel_acesso < 10:
        aba_atual = 'perfil'
    else:
        aba_atual = solicitada or 'perfil'

    # --- 4. PREPARAÇÃO DO WTFORMS E DROPDOWNS ---
    form_perfil = FormPerfil(obj=perfil_usuario)
    form_perfil.estado_civil.choices = [(e.id, e.estado_civil) for e in EstadoCivil.query.all()]
    form_perfil.genero.choices = [(g.id, g.genero) for g in Generos.query.all()]

    lista_generos = Generos.query.all()
    contagem_memorias = VinculoUsuarioLocal.query.filter_by(usuario_id=id_usuario).count()

    # --- 5. RENDERIZAÇÃO PURA ---
    return render_template(
        'homepage.html',
        aba=aba_atual,
        usuario=usuario,
        perfil=perfil_usuario,
        form=form_perfil,
        generos=lista_generos,
        form_apelido=FormApelido(),
        form_convite=FormConvite(),
        meus_locais=VinculoUsuarioLocal.query.filter_by(usuario_id=id_usuario).all(),
        contagem_memorias=contagem_memorias,
        edicao_livre=(current_user.nivel_acesso >= 10),
        contagem_preferencias=usuario.interesses.count() if hasattr(usuario, 'interesses') else 0
    )


@current_app.route('/adicionar_apelido', methods=['POST'])
@login_required
def adicionar_apelido():
    try:
        from feedin.forms import FormApelido
        form_a = FormApelido()

        if form_a.validate_on_submit():
            from feedin.models import Apelidos
            novo_apelido = form_a.apelido.data.strip()

            apelido_existente = Apelidos.query.filter_by(
                id_perfil=current_user.perfil.id,
                apelido=novo_apelido
            ).first()

            if not apelido_existente:
                item = Apelidos(id_perfil=current_user.perfil.id, apelido=novo_apelido)
                database.session.add(item)
                database.session.commit()
                flash("Apelido adicionado com sucesso!", "success")
            else:
                flash("Você já adicionou esse apelido.", "warning")
        else:
            flash("Formato de apelido inválido.", "danger")

    except Exception as e:
        database.session.rollback()
        print(f"❌ ERRO AO INSERIR APELIDO: {e}")
        flash("Erro técnico ao salvar apelido.", "danger")

    # =================================================================
    # RETORNO CORRETO: Devolve para a tela de Configurações na aba Dados
    # =================================================================
    return redirect(url_for('configuracoes', aba='perfil'))


@current_app.route('/excluir_apelido/<int:id_apelido>', methods=['GET', 'POST'])
@login_required
def excluir_apelido(id_apelido):
    try:
        from feedin.models import Apelidos
        apelido_obj = Apelidos.query.get_or_404(id_apelido)

        if apelido_obj.perfil.id_usuario == current_user.id:
            database.session.delete(apelido_obj)
            database.session.commit()
            flash("Apelido removido com sucesso!", "success")
        else:
            flash("Ação não autorizada.", "danger")

    except Exception as e:
        database.session.rollback()
        print(f"❌ ERRO AO EXCLUIR APELIDO: {e}")
        flash("Erro ao tentar remover o apelido.", "danger")

    # =================================================================
    # RETORNO CORRETO: Devolve para a tela de Configurações na aba Dados
    # =================================================================
    return redirect(url_for('configuracoes', aba='perfil'))


@current_app.route('/editar_apelido/<int:id_apelido>', methods=['POST'])
@login_required
def editar_apelido(id_apelido):
    apelido_obj = Apelidos.query.get_or_404(id_apelido)
    perfil = Perfil.query.get(apelido_obj.id_perfil)

    if not perfil or current_user.id != perfil.id_usuario:
        abort(403)

    novo_valor = request.form.get('novo_apelido')
    if novo_valor:
        apelido_obj.apelido = novo_valor
        database.session.commit()
        flash("Apelido atualizado!", "success")

        # ... (lógica de banco de dados anterior) ...
        database.session.commit()
        flash("Atualizado com sucesso!", "success")

        # O SEGREDO ESTÁ AQUI:
        # Redireciona para a página de perfil completa, sem especificar abas que podem virar fragmentos.
        return redirect(request.referrer or url_for('get_perfil', id_usuario=current_user.id))


@current_app.route('/admin/mudar_nivel/<int:id_alvo>/<int:novo_nivel>')
@login_required
def mudar_nivel(id_alvo, novo_nivel):
    alvo = Usuario.query.get_or_404(id_alvo)

    sucesso, mensagem = processar_mudanca_nivel(alvo, novo_nivel, executor=current_user)

    if sucesso:
        database.session.commit()
        flash(mensagem, 'success')
    else:
        flash(mensagem, 'danger')

    return redirect(url_for('admin_sistema'))


@current_app.route('/admin/backup-database', methods=['GET'])
def backup_database():
    # Caminho do seu banco de dados SQLite. Ajuste o nome do arquivo para o seu real (ex: instance/feedin.db)
    base_dir = os.path.abspath(os.path.dirname(__file__))
    db_path = os.path.join(base_dir, 'instance', 'feedin.db')  # certifique-se do caminho correto

    if os.path.exists(db_path):
        try:
            return send_file(
                db_path,
                mimetype='application/x-sqlite3',
                as_attachment=True,
                download_name=f"backup_feedin_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db"
            )
        except Exception as e:
            return f"Erro ao gerar backup: {str(e)}", 500
    else:
        abort(404, description="Arquivo de banco de dados não encontrado.")


@current_app.route("/convidar_parente", methods=['GET', 'POST'])
@login_required
def convidar_parente():
    # Extraímos o papel do usuário logado (ex: 10, 100, 999)
    # Assumindo que seu Model 'Usuario' tem o campo 'nivel_acesso' ou similar
    papel_usuario = current_user.nivel_acesso

    if request.method == 'POST':
        email_destinatario = request.form.get('email')
        id_grau = request.form.get('id_grau')

        usuario_destinatario = Usuario.query.filter_by(email=email_destinatario).first()

        if usuario_destinatario:
            novo_convite = Parentesco(
                id_usuario_remetente=current_user.id,
                id_usuario_destinatario=usuario_destinatario.id,
                id_grau=id_grau,
                status='pendente'
            )
            database.session.add(novo_convite)
            database.session.commit()
            flash(f"Convite enviado!", "success")
        else:
            # Lógica de convite externo (WhatsApp)
            link_convite = f"https://feedin.com.br/registrar?indicado_por={current_user.id}"
            return render_template('compartilhar_convite.html', link=link_convite, id_usuario=current_user.id,
                                   papel=papel_usuario)

        # REDIRECT AJUSTADO
        return redirect(url_for('dashboard', id_usuario=current_user.id))

    graus = GrauParentesco.query.all()
    return render_template('convidar_parente.html', graus=graus, id_usuario=current_user.id, papel=papel_usuario)


@current_app.route('/aceitar_conexao/<int:conexao_id>', methods=['POST'])
@login_required
def aceitar_conexao(conexao_id):
    # 1. Localiza a conexão pendente
    conexao = Conexoes.query.get_or_404(conexao_id)

    # Segurança: Garante que só o destinatário pode aceitar
    if conexao.id_destinatario != current_user.id:
        flash('Ação não permitida.', 'danger')
        return redirect(url_for('dashboard', aba='conexoes'))

    # 2. Muda o status para 'aceito'
    conexao.status = 'aceito'
    conexao.data_aceite = datetime.utcnow()  # <--- Alinhado com a sua Model!

    # 3. CRIA A MEMÓRIA SOCIAL (O que vai para o Feed)
    # É aqui que a mágica acontece para o seu layout bonitinho
    nova_memoria = Memoria(
        id_usuario=current_user.id,  # Quem aceitou
        id_conexao=conexao.id,  # Vincula ao ID da conexão
        titulo="Rede Fortalecida!",  # O título que você queria
        descricao="estabeleceu um vínculo de confiança com",  # A "ponte" entre os nomes
        privacidade='publico'
    )

    # Verifica quantos convites o REMETENTE já teve aceitos
    total_aceitos = Conexoes.query.filter_by(id_remetente=conexao.id_remetente, status='aceito').count()

    remetente = Usuario.query.get(conexao.id_remetente)
    if total_aceitos >= 10 and not remetente.is_pioneiro:
        remetente.is_pioneiro = True
        # Aqui poderíamos criar uma memória festiva: "Fulano tornou-se um Pioneiro!"
        database.session.commit()

    try:
        database.session.add(nova_memoria)
        database.session.commit()
        flash(f'Conexão com {conexao.remetente.username} confirmada!', 'success')
    except Exception as e:
        database.session.rollback()
        flash('Erro ao confirmar conexão.', 'danger')

    return redirect(url_for('dashboard', aba='conexoes'))


@current_app.route('/desfazer_conexao/<int:usuario_id>', methods=['POST'])
@login_required
def desfazer_conexao(usuario_id):
    """
    Desconecta o usuário salvando todo o contexto e motivos em uma tabela
    de histórico dedicada, limpando o feed e a listagem ativa.
    """
    # 1. Localiza a conexão ativa
    conexao = Conexoes.query.filter(
        ((Conexoes.id_remetente == current_user.id) & (Conexoes.id_destinatario == usuario_id) & (
                    Conexoes.status == 'aceito')) |
        ((Conexoes.id_remetente == usuario_id) & (Conexoes.id_destinatario == current_user.id) & (
                    Conexoes.status == 'aceito'))
    ).first_or_404()

    # Pega o motivo vindo do formulário (se houver)
    motivo = request.form.get('motivo_desconexao', '')

    try:
        # 2. Registra o histórico detalhado na nova tabela
        historico = Desconexoes(
            id_conexao_original=conexao.id,
            id_solicitante=current_user.id,
            id_ex_parceiro=usuario_id,
            categoria_original=conexao.categoria,
            id_local_contexto=conexao.id_local_contexto,
            data_original_aceite=conexao.data_aceite,
            motivo_desconexao=motivo
        )
        database.session.add(historico)

        # 3. Atualiza o status na tabela principal para tirá-los da rede ativa
        conexao.status = 'desconectado'

        # 4. Esconde a Memória Social mudando a privacidade para privado
        memoria_social = Memoria.query.filter_by(id_conexao=conexao.id).first()
        if memoria_social:
            memoria_social.privacidade = 'privado'

        database.session.commit()
        flash('Vínculo desfeito com sucesso. Seu espaço foi atualizado.', 'success')

    except Exception as e:
        database.session.rollback()
        flash('Erro ao processar a desconexão.', 'danger')
        print(f"Erro ao salvar histórico de desconexão: {e}")

    return redirect(url_for('dashboard', aba='conexoes'))


@current_app.route('/bloquear_usuario/<int:id_alvo>', methods=['POST'])
@login_required
def bloquear_usuario(id_alvo):
    """
    Bloqueio definitivo por transição de status.
    Preserva todo o histórico de conexões e desconexões passadas para fins de auditoria.
    """
    if id_alvo == current_user.id:
        flash("Ação inválida.", "danger")
        return redirect(url_for('dashboard'))

    # Coleta de contexto para a inteligência de segurança
    categoria = request.form.get('categoria_motivo', 'outros')
    relato = request.form.get('relato_usuario', '')
    local_id = request.form.get('id_local_contexto')

    try:
        # 1. SOFT DELETE: Em vez de apagar, muda o status da conexão para 'bloqueado'
        # Captura qualquer vínculo (pendente, aceito ou já desconectado) e altera o estado
        conexoes_mutuas = Conexoes.query.filter(
            ((Conexoes.id_remetente == current_user.id) & (Conexoes.id_destinatario == id_alvo)) |
            ((Conexoes.id_remetente == id_alvo) & (Conexoes.id_destinatario == current_user.id))
        ).all()

        for conexao in conexoes_mutuas:
            conexao.status = 'bloqueado'

        # 2. HISTÓRICO DE DESCONEXÕES: Não mexemos em nada!
        # Deixamos as linhas da tabela Desconexoes intactas, pois servem de prova cronológica.

        # 3. REGISTRO DO MURO (Inteligência para o Admin)
        # Criamos o registro na tabela Bloqueios para o sistema saber quem foi o autor da ação
        ja_bloqueado = Bloqueios.query.filter_by(id_autor=current_user.id, id_alvo=id_alvo).first()

        if not ja_bloqueado:
            novo_bloqueio = Bloqueios(
                id_autor=current_user.id,
                id_alvo=id_alvo,
                id_local_contexto=int(local_id) if local_id else None,
                categoria_motivo=categoria,
                relato_usuario=relato
            )
            database.session.add(novo_bloqueio)

        # 4. OCULTAR MEMÓRIA SOCIAL DO FEED
        # Garante que qualquer memória atrelada às conexões alteradas fique privada imediatamente
        for conexao in conexoes_mutuas:
            memoria_social = Memoria.query.filter_by(id_conexao=conexao.id).first()
            if memoria_social:
                memoria_social.privacidade = 'privado'

        database.session.commit()
        flash("Usuário bloqueado permanentemente.", "success")

    except Exception as e:
        database.session.rollback()
        flash("Erro ao processar o bloqueio definitivo.", "danger")
        print(f"Erro crítico na rota bloquear_usuario: {e}")

    return redirect(url_for('dashboard', aba='conexoes'))


@current_app.route("/responder_convite/<int:id_convite>/<string:acao>", methods=['POST', 'GET'])
@login_required
def responder_convite(id_convite, acao):
    convite = Parentesco.query.get_or_404(id_convite)
    papel_usuario = current_user.nivel_acesso

    if convite.id_usuario_destinatario != current_user.id:
        flash("Acesso negado.", "danger")
        return redirect(url_for("dashboard", aba='feed'))

    if acao == 'aceitar':
        convite.status = 'aceito'
        convite.data_aceite = datetime.now(timezone.utc)
        flash("Conexão confirmada!", "success")
    elif acao == 'recusar':
        convite.status = 'recusado'
        convite.data_recusa = datetime.now(timezone.utc)
        convite.observacao_recusa = request.form.get('justificativa')
        flash("Convite recusado.", "info")

    database.session.commit()

    # REDIRECT AJUSTADO
    return redirect(url_for("dashboard", aba='feed'))


@current_app.context_processor
def inject_global_vars():
    # Iniciamos o dicionário com os dados das tabelas auxiliares
    # (Eles podem estar disponíveis mesmo para visitantes, se necessário)
    contexto = {
        'generos': Generos.query.all(),
        'estados': EstadoCivil.query.all()
    }

    # Adicionamos o papel apenas se o usuário estiver logado
    if current_user.is_authenticated:
        contexto['papel'] = pega_papel(current_user.id)
    else:
        contexto['papel'] = 'visitante'

    return contexto


def sugerir_conexoes_reais(usuario_atual):
    from flask import current_app
    from sqlalchemy import and_, or_, not_
    from feedin.models import VinculoUsuarioLocal, usuarios_interesses, Taxonomia, Usuario

    data_fim_beta = current_app.config.get('DATA_FIM_BETA')
    is_beta = True
    if data_fim_beta:
        agora = datetime.now(data_fim_beta.tzinfo) if data_fim_beta.tzinfo else datetime.now()
        is_beta = agora < data_fim_beta

    # 1. Identifica as TAXONOMIAS (Tags) que o usuário atual segue
    minhas_tags_ids = [
        r.taxonomia_id for r in database.session.query(usuarios_interesses.c.taxonomia_id)
        .filter(usuarios_interesses.c.usuario_id == usuario_atual.id).all()
    ]

    # 🚨 MUDANÇA CRUCIAL: Se o usuário atual não segue NENHUMA tag ainda,
    # não sugerimos ninguém por afinidade (tela limpa até ele interagir)
    if not minhas_tags_ids:
        return []

    # 2. Base da Query focada em trazer Usuários
    query = database.session.query(Usuario)

    # 3. Trava de Ferro: O usuário sugerido DEVE seguir pelo menos uma das minhas tags
    subquery_usuarios_com_mesmo_gosto = database.session.query(usuarios_interesses.c.usuario_id) \
        .filter(usuarios_interesses.c.taxonomia_id.in_(minhas_tags_ids))

    query = query.filter(Usuario.id.in_(subquery_usuarios_com_mesmo_gosto))

    # 4. Filtro de Localidade (Vira um refinamento opcional, não uma porta aberta)
    meus_locais_ids = [v.local_id for v in VinculoUsuarioLocal.query.filter_by(usuario_id=usuario_atual.id).all()]
    if meus_locais_ids:
        query = query.join(VinculoUsuarioLocal, Usuario.id == VinculoUsuarioLocal.usuario_id) \
            .filter(VinculoUsuarioLocal.local_id.in_(meus_locais_ids))

    # 5. Filtros Universais (Evita auto-sugestão e duplicações)
    query = query.filter(Usuario.id != usuario_atual.id)
    query = query.filter(Usuario.active == True)
    query = query.filter(Usuario.nivel_acesso >= 10)  # Garante que o sugerido seja homologado

    # Filtro de "Já são amigos"
    ids_amigos = [a.id for a in usuario_atual.amigos]
    if ids_amigos:
        query = query.filter(not_(Usuario.id.in_(ids_amigos)))

    # 6. LÓGICA DE FIADOR (Fora do Beta)
    if not is_beta:
        from feedin.models import Conexoes
        query = query.join(Conexoes, (Usuario.id == Conexoes.id_destinatario) | (Usuario.id == Conexoes.id_remetente)) \
            .filter(Conexoes.status == 'aceito') \
            .filter(or_(
            Conexoes.id_remetente.in_(ids_amigos),
            Conexoes.id_destinatario.in_(ids_amigos)
        ))

    # 7. Finalização e Sorteio
    from sqlalchemy import func
    sugestoes = query.distinct().order_by(func.random()).limit(10).all()

    return [{'usuario': u} for u in sugestoes]


#------------ Rota obrigatória para os beta-testers, a adição de locais, que servirão para concentrar novos usuários que chegarem
@current_app.route('/primeiros-passos')
@login_required
def onboarding_pioneiro():
    if current_user.nivel_acesso < 10:
        return redirect(url_for('get_perfil', id_usuario=current_user.id))

    # O HTML do onboarding pode estar tentando ler 'perfil.nome' ou algo do tipo
    # Se você não passar o objeto perfil, ele quebra silenciosamente.
    perfil = current_user.perfil

    return render_template('onboarding_pioneiro.html',
                           perfil=perfil,
                           usuario=current_user)


@current_app.route('/concluir_etapa_pioneiro')
@login_required
def concluir_etapa_pioneiro():
    perfil = current_user.perfil

    # 1. Segurança: Verifica se tem o básico (Data de Nascimento)
    if not perfil or not perfil.data_nascimento or perfil.data_nascimento.year == 1900:
        flash("Por favor, preencha sua data de nascimento para continuar.", "warning")
        return redirect(url_for('dashboard'))

    # 2. Contagem de Locais (Memórias)
    contagem_locais = VinculoUsuarioLocal.query.filter_by(usuario_id=current_user.id).count()

    if contagem_locais == 0:
        flash("Dados básicos salvos! Agora, registre ao menos um local importante para você.", "info")
        return redirect(url_for('dashboard', aba='perfil'))  # Ou a aba de locais

    # 3. O Pulo do Gato: Verificação de  (Gostos)
    contagem_interesses = len(current_user.interesses)

    if contagem_interesses < 10:
        # Se ele tentou concluir mas não tem os 10 gostos, mandamos para lá!
        flash(
            f"Você já registrou {contagem_locais} locais! Agora só falta escolher 10 interesses para liberar seu selo de Pioneiro.",
            "primary")
        return redirect(url_for('dashboard', aba='preferencias'))

    # 4. Se ele CHEGOU aqui e JÁ TEM TUDO (raro, mas possível por URL direta)
    if current_user.nivel_acesso < 10:
        from feedin.utils import processar_mudanca_nivel
        processar_mudanca_nivel(current_user, 10)
        database.session.commit()

        sucesso, mensagem = processar_mudanca_nivel(current_user, 10)
        if sucesso:
            database.session.commit()

    flash("Incrível! Seu perfil está completo.", "success")
    return redirect(url_for('dashboard', aba='feed'))


@login_required
def enviar_solicitacao(id_destinatario):
    # Coleta os dados básicos do formulário
    categoria = request.form.get('categoria')
    id_referencia = request.form.get('id_referencia')
    id_contexto = request.form.get('id_contexto')
    id_parentesco = request.form.get('id_parentesco')

    # Parâmetro preventivo: indica se o usuário já clicou em "Ignorar aviso e conectar mesmo assim"
    confirmado_historico = request.form.get('confirmado_historico') == 'true'

    # 1. PROTEÇÃO/MEMÓRIA SOCIAL: Verifica se o usuário já desfez vínculo com essa pessoa no passado
    historico_rompimento = Desconexoes.query.filter_by(
        id_solicitante=current_user.id,
        id_ex_parceiro=id_destinatario
    ).order_by(Desconexoes.data_desconexao.desc()).first()

    # Se existe um passado e o usuário NÃO clicou no botão de confirmação forçada ainda:
    if historico_rompimento and not confirmado_historico:
        data_str = historico_rompimento.data_desconexao.strftime('%d/%m/%Y')
        motivo = historico_rompimento.motivo_desconexao or "Nenhum motivo anotado na época."

        # Alerta o usuário trazendo o motivo guardado na "caixa-preta"
        flash(
            f"⚠️ Lembrete do FeedIn: Você desfez um vínculo com este usuário em {data_str}. "
            f"Sua anotação na época foi: '{motivo}'. Verifique se deseja restabelecer o contato.",
            "warning"
        )
        # Retorna para o dashboard. Na interface, você pode usar esse flash para renderizar
        # um botão de envio contendo o input 'confirmado_historico' como 'true'.
        return redirect(url_for('dashboard'))

    # 2. Verifica se já existe uma conexão ATIVA ou PENDENTE para evitar duplicidade
    existente = Conexoes.query.filter(
        ((Conexoes.id_remetente == current_user.id) & (Conexoes.id_destinatario == id_destinatario)) |
        ((Conexoes.id_remetente == id_destinatario) & (Conexoes.id_destinatario == current_user.id))
    ).filter(Conexoes.status.in_(['pendente', 'aceito'])).first()  # <-- Importante: foca apenas nas ativas/pendentes

    if existente:
        flash("Já existe uma solicitação ou conexão ativa com este usuário.", "info")
        return redirect(url_for('dashboard'))

    # 3. REAPROVEITAMENTO OU CRIAÇÃO DA CONEXÃO
    # Se a conexão anterior estava como 'desconectado', nós apenas limpamos e reativamos a linha existente
    conexao_antiga = Conexoes.query.filter(
        ((Conexoes.id_remetente == current_user.id) & (Conexoes.id_destinatario == id_destinatario)) |
        ((Conexoes.id_remetente == id_destinatario) & (Conexoes.id_destinatario == current_user.id))
    ).filter_by(status='desconectado').first()

    try:
        if conexao_antiga:
            # Atualiza a linha antiga para evitar inflar o banco com duplicados do mesmo par
            conexao_antiga.id_remetente = current_user.id  # Garante que o remetente atual é quem está pedindo agora
            conexao_antiga.id_destinatario = id_destinatario
            conexao_antiga.status = 'pendente'
            conexao_antiga.data_solicitacao = datetime.now(timezone.utc)
            conexao_antiga.categoria = categoria
            conexao_antiga.id_referencia_comum = id_referencia if id_referencia else None
            conexao_antiga.id_parentesco = id_parentesco if categoria == 'familia' else None
            conexao_antiga.id_grupo_social = id_contexto if categoria == 'social' else None
            conexao_antiga.id_empresa_contexto = id_contexto if categoria == 'profissional' else None

            # Reseta as datas de aceite/recusa antigas para o novo ciclo
            conexao_antiga.data_aceite = None
            conexao_antiga.data_recusa = None
        else:
            # Se nunca houve conexão nenhuma antes, cria uma nova do zero
            nova_conexao = Conexoes(
                id_remetente=current_user.id,
                id_destinatario=id_destinatario,
                id_referencia_comum=id_referencia if id_referencia else None,
                categoria=categoria,
                id_parentesco=id_parentesco if categoria == 'familia' else None,
                id_grupo_social=id_contexto if categoria == 'social' else None,
                id_empresa_contexto=id_contexto if categoria == 'profissional' else None,
                status='pendente'
            )
            database.session.add(nova_conexao)

        database.session.commit()
        flash("Solicitação de conexão enviada com sucesso!", "success")

    except Exception as e:
        database.session.rollback()
        flash("Erro ao enviar solicitação.", "danger")
        print(f"Erro na rota enviar_solicitacao: {e}")

    return redirect(url_for('dashboard'))

@current_app.route("/cancelar-convite/<int:id_conexao>", methods=["POST"])
@login_required
def cancelar_convite(id_conexao):
    # Buscamos a conexão
    conexao = Conexoes.query.get_or_404(id_conexao)

    # SEGURANÇA: Só quem enviou (remetente) pode cancelar enquanto estiver pendente
    if conexao.id_remetente != current_user.id:
        flash("Você não tem permissão para cancelar esta solicitação.", "danger")
        return redirect(url_for('dashboard', aba='conexoes'))

    if conexao.status != 'pendente':
        flash("Esta conexão já foi processada e não pode mais ser cancelada.", "warning")
        return redirect(url_for('dashboard', aba='conexoes'))

    try:
        database.session.delete(conexao)
        database.session.commit()
        flash("Solicitação de conexão cancelada com sucesso.", "success")
    except Exception as e:
        database.session.rollback()
        flash("Erro ao cancelar solicitação. Tente novamente.", "danger")
        print(f"Erro ao cancelar: {e}")

    return redirect(url_for('dashboard', aba='conexoes'))


def analisar_perfis_de_risco(limite_bloqueios=3, dias_retroativos=30):
    """
    Varre o banco de dados em busca de usuários que receberam múltiplos bloqueios
    de pessoas diferentes recentemente, indicando um potencial stalker.
    """
    desde_quando = datetime.now(timezone.utc) - timedelta(days=dias_retroativos)

    # Query que agrupa os bloqueios por usuário alvo e conta quantos ele recebeu
    alertas = database.session.query(
        Bloqueios.id_alvo,
        database.func.count(Bloqueios.id).label('total_bloqueios')
    ).filter(
        Bloqueios.data_bloqueio >= desde_quando
    ).group_by(
        Bloqueios.id_alvo
    ).having(
        database.func.count(Bloqueios.id) >= limite_bloqueios
    ).all()

    return alertas  # Retorna uma lista de [ (id_do_sujeito, quantidade_de_bloqueios), ... ]


# ------------> Rotas para tratamento de ações administrativas
def apenas_admin(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated or current_user.nivel_acesso < 9999:
            abort(403)  # Proibido
        return f(*args, **kwargs)
    return decorated_function


# ------------> rota que renderiza a central e a rota específica que dispara o download do CSV da tabela "Locais".

@current_app.route('/admin/dashboard')
@current_app.route('/admin/dashboard/<int:pai_id>')
@login_required
@apenas_admin  # Padronizado para segurança total do ecossistema
def admin_sistema(pai_id=None):
    # 1. CARREGAMENTO DOS TERMOS DE TAXONOMIA BASEADO NO GRAFO REAL
    pai_selecionado = Taxonomia.query.get(pai_id) if pai_id else None

    # AJUSTE PONTUAL: Utiliza o backref 'subitens' dinâmico da sua model
    qtd_filhos = pai_selecionado.subitens.count() if pai_selecionado else 0

    # AJUSTE PONTUAL: Utiliza o relacionamento real 'contextos' que aponta para cima
    avos = pai_selecionado.contextos if pai_selecionado else []

    # 2. CARREGAMENTO DOS STATS DO PAINEL
    stats = {
        'usuarios': Usuario.query.count(),
        'pioneiros': Usuario.query.filter_by(is_pioneiro=True).count(),
        'taxonomia': Taxonomia.query.count()
    }

    # =================================================================
    # 3. AJUSTE DA ORDENAÇÃO ALFABÉTICA (Blindado contra nomes vazios)
    # =================================================================
    todos_usuarios = Usuario.query.order_by(Usuario.username.asc()).all()

    agrupado_bruto = {}
    for u in todos_usuarios:
        # Trava de segurança contra usernames nulos, vazios ou com espaços
        nome_limpo = u.username.strip() if u.username else ""
        letra = nome_limpo[0].upper() if nome_limpo else '#'

        if letra not in agrupado_bruto:
            agrupado_bruto[letra] = []
        agrupado_bruto[letra].append(u)

    usuarios_agrupados = {letra: agrupado_bruto[letra] for letra in sorted(agrupado_bruto.keys())}

    # 4. CARREGAMENTO DOS DADOS DE STAFF E DEPARTAMENTOS DO CORE
    staff_membros = CoreStaff.query.all()
    departamentos_core = CoreDepartamento.query.filter_by(ativo=True).all()

    # 5. CARREGAMENTO DA FILA DE HOMOLOGAÇÃO (SEÇÃO 6) E SUPORTE (SEÇÃO 7)
    depto_homologacao = CoreDepartamento.query.filter_by(codigo='homologacao').first()

    pendencias_homologacao = []
    if depto_homologacao:
        pendencias_homologacao = CoreAcaoPendente.query.filter_by(
            departamento_id=depto_homologacao.id,
            status='pendente'
        ).order_by(CoreAcaoPendente.criado_em.desc()).all()

    # 🔍 Busca todos os chamados pendentes de suporte ou de outros departamentos (que não sejam homologação pura)
    query_suporte = CoreAcaoPendente.query.filter_by(status='pendente')
    if depto_homologacao:
        query_suporte = query_suporte.filter(CoreAcaoPendente.departamento_id != depto_homologacao.id)

    pendencias_suporte = query_suporte.order_by(CoreAcaoPendente.criado_em.desc()).all()

    # 🔍 PRINT DE DIAGNÓSTICO RÁPIDO NO TERMINAL DO PYCHARM
    print(
        f"\n[DEBUG ADMIN DASHBOARD] Homologações: {len(pendencias_homologacao)} | Suporte/Outros: {len(pendencias_suporte)}\n")

    return render_template(
        'admin/dashboard.html',
        stats=stats,
        pai_selecionado=pai_selecionado,
        avos=avos,
        qtd_filhos=qtd_filhos,
        usuarios_agrupados=usuarios_agrupados,
        staff_membros=staff_membros,
        departamentos_core=departamentos_core,
        pendencias_homologacao=pendencias_homologacao,  # <--- Alimentando a Seção 6
        pendencias_suporte=pendencias_suporte  # <--- Alimentando a Seção 7 (Suporte)
    )


@current_app.route('/admin/taxonomia/processar-pai', methods=['POST'])
@login_required
@apenas_admin
def admin_processar_pai():
    nome_pai = request.form.get('termo_pai', '').strip()
    if not nome_pai:
        flash('Por favor, digite um termo válido.', 'warning')
        return redirect(url_for('admin_sistema'))

    termo = Taxonomia.query.filter_by(nome=nome_pai).first()
    if not termo:
        termo = Taxonomia(
            nome=nome_pai,
            status='homologado',
            data_criacao=datetime.now(timezone.utc),
            data_homologacao=datetime.now(timezone.utc),
            visivel_usuario=True,
            visivel_negocio=True
        )
        database.session.add(termo)
        database.session.commit()
        flash(f'Novo termo "{nome_pai}" criado e definido como Pai.', 'success')
    else:
        flash(f'Termo "{nome_pai}" carregado com sucesso.', 'info')

    return redirect(url_for('admin_sistema', pai_id=termo.id))


@current_app.route('/admin/taxonomia/selecionar-pai/<int:pai_id>')
@login_required
@apenas_admin
def admin_selecionar_pai_id(pai_id):
    pai = Taxonomia.query.get_or_404(pai_id)
    pai.visivel_usuario = False
    pai.visivel_negocio = True
    database.session.commit()
    flash(f"Termo Pai '{pai.nome}' selecionado e configurado via ID.", "success")
    return redirect(url_for('admin_sistema', pai_id=pai.id))


@current_app.route('/admin/taxonomia/alternar-visibilidade/<int:pai_id>')
@login_required
@apenas_admin
def admin_alternar_visibilidade_pai(pai_id):
    pai = Taxonomia.query.get_or_404(pai_id)

    # Inversão cirúrgica de estado booleano (Toggle)
    pai.visivel_usuario = not pai.visivel_usuario
    pai.visivel_negocio = True  # Garante a persistência da regra de negócio

    database.session.commit()
    return redirect(url_for('admin_sistema', pai_id=pai.id))


@current_app.route('/admin/taxonomia/vincular-filho-existente/<int:pai_id>', methods=['POST'])
@login_required
def admin_vincular_filho_existente(pai_id):
    if current_user.nivel_acesso < 9999:
        return redirect(url_for('dashboard'))

    pai_termo = Taxonomia.query.get_or_404(pai_id)
    nome_filho = request.form.get('termo_child_existe', '').strip()

    if not nome_filho:
        return redirect(url_for('admin_sistema', pai_id=pai_id))

    filho = Taxonomia.query.filter_by(nome=nome_filho).first()
    if not filho:
        flash(f'O termo "{nome_filho}" não foi encontrado na base para vinculação.', 'danger')
        return redirect(url_for('admin_sistema', pai_id=pai_id))

    # CORRIGIDO: Vincula usando a coluna exata 'filho_id'
    conexao_existe = database.session.query(taxonomia_conexoes).filter(
        taxonomia_conexoes.c.pai_id == pai_termo.id,
        taxonomia_conexoes.c.filho_id == filho.id
    ).first()

    if not conexao_existe:
        insercao = taxonomia_conexoes.insert().values(pai_id=pai_termo.id, filho_id=filho.id)
        database.session.execute(insercao)
        database.session.commit()
        flash(f'"{filho.nome}" agora é um subitem de "{pai_termo.nome}".', 'success')

    return redirect(url_for('admin_sistema', pai_id=pai_id))


@current_app.route('/admin/taxonomia/autocomplete')
@login_required
@apenas_admin
def admin_taxonomia_autocomplete():
    termo_busca = request.args.get('q', '').strip()

    if not termo_busca or len(termo_busca) < 2:
        return jsonify([])  # Só começa a buscar a partir de 2 caracteres para poupar o banco

    # Busca na tabela real pelo nome, ignorando maiúsculas/minúsculas (ilike)
    sugestoes = Taxonomia.query.filter(
        Taxonomia.nome.ilike(f'%{termo_busca}%')
    ).limit(10).all()

    # Retorna uma lista simples de strings com os nomes encontrados
    lista_nomes = [t.nome for t in sugestoes]
    return jsonify(lista_nomes)


@current_app.route('/admin/taxonomia/inserir-filho-manual/<int:pai_id>', methods=['POST'])
@login_required
def admin_inserir_filho_manual(pai_id):
    if current_user.nivel_acesso < 9999:
        return redirect(url_for('dashboard'))

    pai_termo = Taxonomia.query.get_or_404(pai_id)
    nome_filho = request.form.get('termo_filho_manual', '').strip()

    if not nome_filho:
        return redirect(url_for('admin_sistema', pai_id=pai_id))

    # 1. Cria o termo se ele não existir
    filho = Taxonomia.query.filter_by(nome=nome_filho).first()
    if not filho:
        filho = Taxonomia(
            nome=nome_filho,
            status='homologado',
            data_criacao=datetime.now(timezone.utc),
            data_homologacao=datetime.now(timezone.utc),
            visivel_usuario=True,  # Deixamos True para que ele possa atuar como Pai dos modelos depois!
            visivel_negocio=True
        )
        database.session.add(filho)
        database.session.commit()

    # 2. CORRIGIDO: Insere o vínculo na tabela associativa usando 'filho_id'
    conexao_existe = database.session.query(taxonomia_conexoes).filter(
        taxonomia_conexoes.c.pai_id == pai_termo.id,
        taxonomia_conexoes.c.filho_id == filho.id
    ).first()

    if not conexao_existe:
        insercao = taxonomia_conexoes.insert().values(pai_id=pai_termo.id, filho_id=filho.id)
        database.session.execute(insercao)
        database.session.commit()
        flash(f'Novo termo "{nome_filho}" criado e vinculado a "{pai_termo.nome}".', 'success')
    else:
        flash(f'O termo "{nome_filho}" já estava vinculado a "{pai_termo.nome}".', 'info')

    return redirect(url_for('admin_sistema', pai_id=pai_id))


@current_app.route('/admin/taxonomia/vincular-pai-raiz/<int:pai_id>', methods=['POST'])
@login_required
def admin_vincular_pai_raiz(pai_id):
    if current_user.nivel_acesso < 9999:
        return redirect(url_for('dashboard'))

    pai_termo = Taxonomia.query.get_or_404(pai_id)
    nome_raiz = request.form.get('raiz_nome', '').strip()

    if not nome_raiz:
        return redirect(url_for('admin_sistema', pai_id=pai_id))

    # 1. Busca ou cria o termo raiz (Avô) na tabela de taxonomia
    raiz = Taxonomia.query.filter_by(nome=nome_raiz).first()
    if not raiz:
        raiz = Taxonomia(
            nome=nome_raiz,
            status='homologado',
            data_criacao=datetime.now(timezone.utc),
            data_homologacao=datetime.now(timezone.utc),
            visivel_usuario=True,
            visivel_negocio=True
        )
        database.session.add(raiz)
        database.session.commit()
    else:
        # PADRONIZAÇÃO AUTOMÁTICA: Se o termo já existia mas estava desconfigurado,
        # o sistema nivela ele para True em ambas as frentes ao virar Avô.
        if not raiz.visivel_usuario or not raiz.visivel_negocio:
            raiz.visivel_usuario = True
            raiz.visivel_negocio = True
            database.session.commit()

    # 2. Insere a conexão na tabela associativa (se ela já não existir)
    conexao_existe = database.session.query(taxonomia_conexoes).filter(
        taxonomia_conexoes.c.pai_id == raiz.id,
        taxonomia_conexoes.c.filho_id == pai_id
    ).first()

    if not conexao_existe:
        insercao = taxonomia_conexoes.insert().values(pai_id=raiz.id, filho_id=pai_id)
        database.session.execute(insercao)
        database.session.commit()
        flash(f'Termo "{pai_termo.nome}" nivelado e vinculado com sucesso ao grupo "{nome_raiz}".', 'success')
    else:
        flash(f'O vínculo entre "{pai_termo.nome}" e "{nome_raiz}" já estava ativo e foi validado.', 'info')

    return redirect(url_for('admin_sistema', pai_id=pai_id))


@current_app.route('/admin/importar-filhos-csv/<int:pai_id>', methods=['POST'])
@login_required
def admin_importar_filhos_csv(pai_id):
    if current_user.nivel_acesso < 9999:
        return redirect(url_for('dashboard'))

    pai_termo = Taxonomia.query.get_or_404(pai_id)

    # Captura o arquivo independentemente do name do input HTML
    arquivo = request.files.get('file') or next(iter(request.files.values()), None)

    if not arquivo or arquivo.filename == '':
        flash('Por favor, envie um arquivo válido.', 'danger')
        return redirect(request.referrer)

    try:
        arquivo.seek(0)
        conteudo = arquivo.read().decode('utf-8-sig').splitlines()

        # Identifica dinamicamente se o CSV usa padrão BR (;) ou americano (,)
        primeira_linha = conteudo[0] if conteudo else ""
        delimitador = ';' if ';' in primeira_linha else ','

        leitor_csv = csv.reader(conteudo, delimiter=delimitador)

        contador_novos = 0
        contador_vinculos = 0

        for linha in leitor_csv:
            if not linha:
                continue

            nome_filho = linha[0].strip()
            if not nome_filho or nome_filho.lower() == 'nome':
                continue

            # ========================================================
            # 1. GARANTIA DO PAI (Ex: Nike ou Tênis)
            # ========================================================
            # O Pai da vez recebe sua ativação comercial própria,
            # pois ele está participando ativamente de um agrupamento estruturado.
            if not pai_termo.visivel_negocio or not pai_termo.visivel_usuario or pai_termo.status != 'homologado':
                pai_termo.visivel_negocio = True
                pai_termo.visivel_usuario = True
                pai_termo.status = 'homologado'
                database.session.commit()

            # ========================================================
            # 2. BUSCA OU CRIAÇÃO DO FILHO (Ex: Air Max ou Nike)
            # ========================================================
            filho = Taxonomia.query.filter_by(nome=nome_filho).first()

            if not filho:
                filho = Taxonomia(
                    nome=nome_filho,
                    status='homologado',
                    data_criacao=datetime.now(timezone.utc),
                    data_homologacao=datetime.now(timezone.utc),
                    visivel_usuario=True,
                    visivel_negocio=True,  # Entra na rede com passaporte comercial ativo!
                    categoria='Gosto'
                )
                database.session.add(filho)
                database.session.commit()
                contador_novos += 1
            else:
                # Auto-cura: Se o termo já existia na base (solto ou pendente),
                # ele é integrado à rede comercial com suas próprias flags ativas.
                alterou = False
                if not filho.visivel_usuario:
                    filho.visivel_usuario = True
                    alterou = True
                if not filho.visivel_negocio:
                    filho.visivel_negocio = True
                    alterou = True
                if filho.status != 'homologado':
                    filho.status = 'homologado'
                    alterou = True

                if alterou:
                    database.session.commit()

            # ========================================================
            # 3. VÍNCULO DO GRAFO (Tabela Intermediária)
            # ========================================================
            # Aqui criamos o elo específico dessa rota, sem travar o termo
            # a um único caminho fixo.
            conexao_existe = database.session.query(taxonomia_conexoes).filter(
                taxonomia_conexoes.c.pai_id == pai_termo.id,
                taxonomia_conexoes.c.filho_id == filho.id
            ).first()

            if not conexao_existe:
                insercao = taxonomia_conexoes.insert().values(
                    pai_id=pai_termo.id,
                    filho_id=filho.id
                )
                database.session.execute(insercao)
                database.session.commit()
                contador_vinculos += 1

        flash(
            f"Sucesso! {contador_novos} novos termos cadastrados e {contador_vinculos} modelos vinculados a {pai_termo.nome}.",
            "success")

    except Exception as e:
        database.session.rollback()
        flash(f"Erro ao processar o arquivo CSV: {str(e)}", "danger")

    return redirect(request.referrer)


@login_required
@apenas_admin
def admin_delete_taxonomia(id):
    termo = Taxonomia.query.get_or_404(id)
    database.session.delete(termo)
    database.session.commit()
    flash(f"Termo '{termo.nome}' removido com sucesso.", "success")
    return redirect(url_for('admin_sistema'))

@current_app.route("/admin/exportar-locais")
@login_required
@apenas_admin
def admin_exportar_locais():
    locais = Local.query.all()

    # Gerar o CSV em memória para download imediato
    output = io.StringIO()
    escritor = csv.writer(output)

    escritor.writerow(['id', 'nome', 'logradouro', 'bairro', 'google_place_id'])

    for l in locais:
        escritor.writerow([l.id, l.nome, l.logradouro, l.bairro, l.google_place_id])

    csv_output = output.getvalue()
    output.close()

    return Response(
        csv_output,
        mimetype="text/csv",
        headers={"Content-disposition": f"attachment; filename=backup_locais_{datetime.now().strftime('%Y%m%d')}.csv"}
    )


@current_app.route("/admin/local/novo", methods=["GET", "POST"])
@login_required
@apenas_admin
def admin_novo_local():
    categorias = Taxonomia.query.order_by(Taxonomia.nome).all()

    if request.method == "POST":
        # Captura os dados limpando strings vazias para None (evita erro de UNIQUE)
        def clean(field):
            val = request.form.get(field)
            return val if val and val.strip() != "" else None

        status_real = request.form.get("esta_ativo") == "1"

        try:
            novo_local = Local(
                nome=request.form.get("nome"),
                logradouro=clean("logradouro"),
                numero=clean("numero"),
                bairro=clean("bairro"),
                cidade=clean("cidade"),
                estado=clean("estado"),
                google_place_id=clean("place_id"),  # Aqui morava o erro!

                # Campos essenciais para o funcionamento
                esta_ativo=status_real,
                status_operacional="ativo",

                verificado=True,
                id_indicador=current_user.id,
                data_cadastro=datetime.now(timezone.utc)
            )

            # Categoria Principal
            id_cat = request.form.get("categoria_id")
            if id_cat:
                novo_local.id_categoria_principal = int(id_cat)

            database.session.add(novo_local)
            database.session.commit()

            flash(f"'{novo_local.nome}' registrado com sucesso!", "success")
            return redirect(url_for('admin_sistema'))

        except Exception as e:
            database.session.rollback()
            print(f"Erro ao salvar local: {e}")
            flash("Erro de integridade ou dados duplicados.", "danger")

    return render_template("admin/form_local.html", categorias=categorias)


# =========================================================================
# 🛡️ GESTÃO DE STAFF E DEPARTAMENTOS DO CORE (INTEGRAÇÃO ADMINISTRATIVA)
# =========================================================================

@current_app.route('/core/admin/staff/cadastrar', methods=['POST'])
@login_required
@apenas_admin
def admin_cadastrar_staff():
    """Cadastra ou atualiza um membro do staff vinculado diretamente ao usuário."""
    usuario_id = request.args.get('usuario_id', type=int) or request.form.get('usuario_id', type=int)

    if not usuario_id:
        flash("Usuário não identificado para vinculação de Staff.", "danger")
        return redirect(url_for('admin_sistema'))

    usuario_alvo = Usuario.query.get_or_404(usuario_id)

    email_profissional = request.form.get('email_profissional', '').strip()
    whatsapp = request.form.get('whatsapp', '').strip()
    cargo = request.form.get('cargo', '').strip()
    rede_social_url = request.form.get('rede_social_url', '').strip()
    deptos_ids = request.form.getlist('departamento_ids')

    if not email_profissional or not whatsapp:
        flash("E-mail profissional e WhatsApp são obrigatórios.", "warning")
        return redirect(url_for('admin_sistema'))

    try:
        staff = CoreStaff.query.filter_by(usuario_id=usuario_alvo.id).first()

        if not staff:
            import uuid
            uuid_temp = getattr(usuario_alvo, 'uuid', None) or str(uuid.uuid4())

            staff = CoreStaff(
                usuario_id=usuario_alvo.id,
                email_profissional=email_profissional,
                whatsapp=whatsapp,
                cargo=cargo,
                ativo=True,
                criado_em=datetime.now(timezone.utc)  # <-- Corrigido usando timezone padrão
            )
            if hasattr(staff, 'rede_social_url'):
                staff.rede_social_url = rede_social_url

            database.session.add(staff)
        else:
            staff.email_profissional = email_profissional
            staff.whatsapp = whatsapp
            staff.cargo = cargo
            if hasattr(staff, 'rede_social_url'):
                staff.rede_social_url = rede_social_url

        database.session.flush()

        # Vínculo dos Departamentos
        CoreStaffDepartamento.query.filter_by(staff_id=staff.id).delete()

        for depto_id in deptos_ids:
            if depto_id.isdigit():
                associacao = CoreStaffDepartamento(
                    staff_id=staff.id,
                    departamento_id=int(depto_id)
                )
                database.session.add(associacao)

        database.session.commit()
        flash(f"Colaborador {usuario_alvo.username} salvo com sucesso no Staff!", "success")

    except Exception as e:
        database.session.rollback()
        flash(f"Erro ao salvar colaborador no Staff: {str(e)}", "danger")

    return redirect(url_for('admin_sistema'))


@current_app.route('/core/admin/staff/<int:staff_id>/excluir', methods=['POST'])
@login_required
@apenas_admin
def admin_excluir_staff(staff_id):
    """Remove um colaborador do staff."""
    try:
        staff = CoreStaff.query.get_or_404(staff_id)
        database.session.delete(staff)
        database.session.commit()
        flash("Colaborador removido do staff com sucesso.", "success")
    except Exception as e:
        database.session.rollback()
        flash(f"Erro ao remover colaborador: {e}", "danger")

    return redirect(url_for('admin_sistema'))


@current_app.route('/core/admin/pendencias/<int:acao_id>/tratar', methods=['POST'])
@login_required
@apenas_admin
def tratar_pendencia_core(acao_id):
    """Processa a decisão do staff sobre uma pendência ou chamado de suporte do Core."""
    acao = CoreAcaoPendente.query.get_or_404(acao_id)
    decisao = request.form.get('decisao')  # 'aprovar' (ou 'concluir') / 'rejeitar'
    parecer = request.form.get('parecer', '').strip()

    try:
        # 1. TRATAMENTO ESPECÍFICO DO MÓDULO EMPRESA (HOMOLOGAÇÃO BASE)
        if acao.modulo and acao.modulo.slug == 'empresa':
            empresa = EseEmpresa.query.get(acao.entidade_id)
            processo = None
            if empresa and empresa.local_id:
                processo = EseProcessoClaim.query.filter_by(local_id=empresa.local_id).order_by(
                    EseProcessoClaim.id.desc()
                ).first()

            if decisao in ['aprovar', 'concluir']:
                if empresa:
                    empresa.status_homologacao = 'homologado'

                    from feedin.modules.empresa.models import ModEmpresaModulo

                    # Prevenção: remove qualquer registro de 'empresa_pro' para que o PRO
                    # só passe a existir após a escolha explícita do usuário na Vitrine.
                    ModEmpresaModulo.query.filter_by(
                        empresa_id=empresa.id,
                        modulo_slug='empresa_pro'
                    ).delete(synchronize_session=False)

                    # Atualiza apenas o registro base do módulo 'empresa', se existir.
                    mod_base_empresa = ModEmpresaModulo.query.filter_by(
                        empresa_id=empresa.id,
                        modulo_slug='empresa'
                    ).first()

                    if mod_base_empresa:
                        mod_base_empresa.status_homologacao = 'homologado'
                        mod_base_empresa.ativo = True
                        database.session.add(mod_base_empresa)

                if processo:
                    processo.status_processo = 'concluido'

                acao.status = 'concluido'

                # Injeção do Passaporte Civil (ModVinculoModulo)
                if processo and processo.usuario_solicitante_id:
                    from feedin.modules.auth.models import ModVinculoModulo, ModCadastroCliente
                    from feedin.models import IdentidadeCivil

                    solicitante_id_str = str(processo.usuario_solicitante_id)
                    usuario_solicitante = ModCadastroCliente.query.get(solicitante_id_str)
                    identidade = IdentidadeCivil.query.filter_by(
                        usuario_id=solicitante_id_str
                    ).first() if usuario_solicitante else None

                    if identidade and identidade.cpf_hash:
                        vinculo_existente = ModVinculoModulo.query.filter_by(
                            cpf_hash=identidade.cpf_hash,
                            modulo_slug='empresa',
                            local_id=empresa.local_id if empresa else None
                        ).first()

                        if not vinculo_existente:
                            novo_vinculo = ModVinculoModulo(
                                cpf_hash=identidade.cpf_hash,
                                modulo_slug='empresa',
                                local_id=empresa.local_id if empresa else None,
                                email_customizado=usuario_solicitante.email if usuario_solicitante else None,
                                ativo=True
                            )
                            database.session.add(novo_vinculo)

                nome_emp = empresa.nome if empresa else "Estabelecimento"
                url_dashboard = None
                try:
                    if empresa:
                        base_externa = request.url_root.rstrip("/")
                        rota_dash = url_for("empresa.dashboard_empresa", empresa_id=empresa.id)
                        url_dashboard = f"{base_externa}{rota_dash}"
                except Exception:
                    url_dashboard = None

                linha_link = (
                    f"1. Acesse o painel da sua empresa: {url_dashboard}\n"
                    if url_dashboard
                    else "1. Acesse o painel da sua empresa no FeedIn.\n"
                )

                titulo_notif = f"Parabéns! Empresa Homologada: {nome_emp}"
                desc_notif = (
                    f"A documentação da empresa '{nome_emp}' foi aprovada na homologação "
                    f"(etapa única de habilitação no Universo Empresarial FeedIn).\n\n"
                    f"Para concluir a ativação dos recursos, siga estes passos:\n"
                    f"{linha_link}"
                    f"2. Clique em 'Vitrine & Extensões'.\n"
                    f"3. Escolha a opção desejada:\n"
                    f"   • 'Ativar Licença Empresa PRO (Teste)' — caso queira utilizar apenas os recursos avançados do perfil da empresa;\n"
                    f"   • 'Degustar Módulo Agenda (Concede PRO)' — para preparar a empresa e iniciar os 30 dias de degustação do Módulo Agenda."
                )
                flash(f"Empresa '{nome_emp}' homologada com sucesso. Próximo passo do cliente: escolher extensão na Vitrine.", "success")

            elif decisao == 'rejeitar':
                if not parecer:
                    flash("É necessário fornecer um parecer detalhando as inconsistências.", "warning")
                    return redirect(url_for('listar_pendencias'))

                if empresa:
                    empresa.status_homologacao = 'pendente_correcao'

                    from feedin.modules.empresa.models import ModEmpresaModulo
                    mod_empresa = ModEmpresaModulo.query.filter_by(empresa_id=empresa.id).first()
                    if mod_empresa:
                        mod_empresa.status_homologacao = 'pendente_correcao'
                        database.session.add(mod_empresa)

                if processo:
                    processo.status_processo = 'pendente_correcao'

                acao.status = 'rejeitado'
                titulo_notif = f"Ação Necessária: Correção de Documentos - {empresa.nome if empresa else ''}"
                desc_notif = f"Inconsistências apontadas pela auditoria:\n{parecer}\nPor favor, envie os documentos corrigidos."
                flash("Ação devolvida para correção.", "warning")

            # Disparo de notificação para o solicitante da empresa
            if processo and processo.usuario_solicitante_id:
                from feedin.modules.core.services.notificacao_core_service import CoreNotificacaoService
                CoreNotificacaoService.registrar_acao_e_notificar(
                    modulo_id=acao.modulo_id,
                    entidade_id=empresa.id if empresa else acao.entidade_id,
                    departamento_codigo='usuario',
                    titulo=titulo_notif,
                    descricao=desc_notif,
                    payload={'token_processo': getattr(processo, 'token_validacao', ''), 'parecer_staff': parecer}
                )

        # 2. TRATAMENTO DE CHAMADOS DE SUPORTE / OUTROS MÓDULOS
        else:
            if decisao in ['aprovar', 'concluir']:
                acao.status = 'concluido'
                flash(f"Chamado/Pendência #{acao_id} concluído com sucesso.", "success")
            elif decisao == 'rejeitar':
                acao.status = 'rejeitado'
                flash(f"Chamado #{acao_id} rejeitado / arquivado.", "warning")

        # Atualização dos metadados da Ação Pendente
        payload = acao.payload_dados or {}
        payload['parecer_staff'] = parecer
        payload['tratado_por'] = getattr(current_user, 'username', 'Staff')
        acao.payload_dados = payload

        database.session.commit()

    except Exception as e:
        database.session.rollback()
        current_app.logger.error(f"❌ Erro ao tratar pendência #{acao_id}: {e}")
        flash(f"Erro ao processar a pendência: {e}", "danger")

    return redirect(url_for('listar_pendencias'))


def obter_atividades_feed(usuario):
    try:
        from datetime import timezone
        # =========================================================================
        # 0. DECLARAÇÃO DE VARIÁVEIS NO TOPO (EVITA ERROS DE ESCOPO)
        # =========================================================================
        data_nascimento_sistema = usuario.data_cadastro
        meus_interesses_ids = [t.id for t in usuario.interesses]

        memorias_locais = [m.local_id for m in VinculoUsuarioLocal.query.filter_by(usuario_id=usuario.id).all()]
        grupos_ids = [m.id_grupo for m in MembroGrupo.query.filter_by(id_usuario=usuario.id).all()]
        locais_negocio = [l.id for l in Local.query.filter(
            (Local.id_empreendedor == usuario.id) | (Local.id_indicador == usuario.id)).all()]
        meus_locais_ids = list(set(memorias_locais + grupos_ids + locais_negocio))

        # 1. Pegar conexões aceitas
        conexoes = Conexoes.query.filter(
            ((Conexoes.id_remetente == usuario.id) | (Conexoes.id_destinatario == usuario.id)),
            (Conexoes.status == 'aceito')
        ).all()

        mapa_amigos = {}
        for c in conexoes:
            amigo_id = c.id_destinatario if c.id_remetente == usuario.id else c.id_remetente
            mapa_amigos[amigo_id] = c.data_solicitacao  # Usando a data de solicitação como marco zero real

        # 2. Filtros de MEMÓRIAS (Usando as variáveis já declaradas)
        filtros_memorias = [Memoria.id_usuario == usuario.id]
        for amigo_id, data_corte in mapa_amigos.items():
            if data_corte:
                if data_corte.tzinfo is None:
                    data_corte = data_corte.replace(tzinfo=timezone.utc)
                filtros_memorias.append(and_(Memoria.id_usuario == amigo_id, Memoria.data_criacao >= data_corte))
        filtros_memorias.append(and_(Memoria.privacidade == 'publico', Memoria.data_criacao >= data_nascimento_sistema))

        # =========================================================================
        # 3. FILTROS DE POSTAGENS - REGRA DE SOBERANIA DAS TAGS
        # =========================================================================
        meus_interesses_ids = [t.id for t in usuario.interesses]
        lista_amigos_ids = [int(id_amigo) for id_amigo in mapa_amigos.keys()]

        condicoes_amigos = []
        for amigo_id, data_corte in mapa_amigos.items():
            if data_corte:
                if data_corte.tzinfo is None:
                    data_corte = data_corte.replace(tzinfo=timezone.utc)

                # --- REGRA 1: POSTAGENS SEM TAG (Porteira Aberta) ---
                # Passa se for post geral do amigo OU se for em um local seu, desde que NÃO tenha tag
                post_sem_tag = and_(
                    ~Postagem.tags_afinidade.any(),
                    or_(
                        Postagem.id_local == None,
                        Postagem.id_local.in_(meus_locais_ids) if meus_locais_ids else False
                    )
                )

                # --- REGRA 2: POSTAGENS COM TAG (Peneira Restritiva) ---
                # Se a publicação tiver tag, ela OBRIGATORIAMENTE precisa bater com seus interesses
                post_com_tag = and_(
                    Postagem.tags_afinidade.any(),
                    Postagem.tags_afinidade.any(Taxonomia.id.in_(meus_interesses_ids)) if meus_interesses_ids else False
                )

                # Unificação para o Amigo: Respeita a data de corte E cai em uma das duas regras acima
                regra_amigo_completa = and_(
                    Postagem.id_usuario == int(amigo_id),
                    Postagem.data_criacao >= data_corte,
                    or_(post_sem_tag, post_com_tag)
                )
                condicoes_amigos.append(regra_amigo_completa)

        # Montamos a estrutura base do OR principal
        regras_or_postagens = [
            Postagem.id_usuario == usuario.id  # Minhas próprias postagens sempre aparecem
        ]

        if condicoes_amigos:
            regras_or_postagens.append(or_(*condicoes_amigos))

        # Critério Global de Interesses (Apenas para quem NÃO é meu amigo)
        # Segue a mesma soberania: se tem tag, exige afinidade
        if meus_interesses_ids:
            condicao_nao_ser_amigo = ~Postagem.id_usuario.in_(lista_amigos_ids) if lista_amigos_ids else True

            regras_or_postagens.append(and_(
                Postagem.tags_afinidade.any(Taxonomia.id.in_(meus_interesses_ids)),
                Postagem.data_criacao >= data_nascimento_sistema,
                condicao_nao_ser_amigo
            ))
        # =========================================================================

        # 4. Execução das Queries (COM CAPTURA DO RAIO-X)
        lista_memorias = Memoria.query.options(
            joinedload(Memoria.autor),
            joinedload(Memoria.local)
        ).filter(or_(*filtros_memorias)).all()

        query_postagens = Postagem.query.options(
            joinedload(Postagem.autor)
        ).filter(
            (Postagem.ativo == True) &
            (or_(*regras_or_postagens))
        )

        # --- O SEU RAIO-X DO SQL NO TERMINAL ---
        #print("\n=== RAIO-X: SQL GERADO PELO SQLALCHEMY ===")
        #print(query_postagens)
        #print("===========================================\n")

        lista_postagens = query_postagens.all()

        # 5. Unificação e Normalização
        todas_atividades = list(lista_memorias) + list(lista_postagens)

        for item in todas_atividades:
            item.url_foto_autor = url_for('servir_foto_perfil', usuario_id=item.id_usuario)

            if isinstance(item, Memoria):
                item.tipo = 'memoria'
                item.local_foco = item.local
                item.autor_objeto = item.autor
                setattr(item, 'usuario_ja_curtiu', item.usuario_ja_curtiu_memoria)
                setattr(item, 'total_curtidas', item.total_curtidas_memoria)

            elif isinstance(item, Postagem):

                item.tipo = 'postagem'
                item.local_foco = getattr(item, 'local', None)
                item.autor_objeto = getattr(item, 'autor', None) or getattr(item, 'usuario', None)

            # 🌟 FORÇA A EXISTÊNCIA DO ATRIBUTO ANÚNCIO COMO ALVO SEGURO
                if not hasattr(item, 'anuncio'):
                    setattr(item, 'anuncio', None)

                if not hasattr(item, 'usuario_ja_curtiu'):
                    setattr(item, 'usuario_ja_curtiu', lambda x: False)

                if not hasattr(item, 'total_curtidas'):
                    setattr(item, 'total_curtidas', 0)

        # 6. Ordenação final
        todas_atividades.sort(key=lambda x: x.data_criacao, reverse=True)
        return todas_atividades[:30]

    except Exception as e:
        print(f"Erro no feed: {e}")
        return []

@current_app.route("/cadastrar_preferencias")
@login_required
def cadastrar_preferencias():
    # Buscamos apenas as categorias PAI (onde id_pai é nulo)
    categorias = Taxonomia.query.filter_by(id_pai=None).order_by(Taxonomia.nome).all()

    # Pegamos as preferências que o usuário já tem (para marcar como check)
    minhas_prefs_ids = [p.id for p in current_user.interesses]

    return render_template("preferencias.html",
                           categorias=categorias,
                           minhas_prefs_ids=minhas_prefs_ids)


@current_app.route('/api/buscar-interesses')
@login_required
def buscar_interesses():
    termo = request.args.get('q', '').strip()
    if len(termo) < 2:
        return jsonify([])

    # LIBERADO: Busca global na tabela Taxonomia para permitir novas marcações
    tags_globais = Taxonomia.query.filter(
        Taxonomia.nome.ilike(f'%{termo}%')
    ).limit(10).all()  # Aumentamos para 10 para dar um leque maior de opções no feed

    return jsonify([{'id': t.id, 'nome': t.nome} for t in tags_globais])


@current_app.route('/salvar_preferencias', methods=['POST'])
@login_required
def salvar_preferencias():
    ids_raw = request.form.get('preferencias_ids', '')
    novos_termos_raw = request.form.get('novos_termos', '')

    try:
        # 1. Obter IDs e Termos
        ids_selecionados = [int(tid) for tid in ids_raw.split(',') if tid.strip().isdigit()]

        # Guardamos uma lista de todas as tags que o usuário mexeu nesta rodada
        # para analisar o volume de interesse delas logo depois de salvar
        tags_para_analisar = []

        # Limpa o relacionamento lazy='dynamic' de forma segura
        interesses_atuais = list(current_user.interesses)
        for interesse in interesses_atuais:
            current_user.interesses.remove(interesse)
            tags_para_analisar.append(interesse)  # Analisa se perdeu interesse

        # Força o SQLAlchemy a processar as remoções antes de começarmos as inserções
        database.session.flush()

        # 2. Adicionar Tags Existentes
        if ids_selecionados:
            tags_existentes = Taxonomia.query.filter(Taxonomia.id.in_(ids_selecionados)).all()
            for tag in tags_existentes:
                current_user.interesses.append(tag)
                tags_para_analisar.append(tag)  # Analisa o ganho de interesse

        # 3. Adicionar Novos Termos (Respeitando sua Model)
        if novos_termos_raw:
            termos_processados = set()

            for nome in novos_termos_raw.split(','):
                nome_limpo = nome.strip()
                if not nome_limpo or nome_limpo in termos_processados:
                    continue
                termos_processados.add(nome_limpo)

                tag_nova = Taxonomia.query.filter_by(nome=nome_limpo).first()
                if not tag_nova:
                    tag_nova = Taxonomia(
                        nome=nome_limpo,
                        status='pendente',
                        visivel_usuario=True,
                        visivel_negocio=False,
                        categoria='Gosto'
                    )
                    database.session.add(tag_nova)
                    database.session.flush()  # Gera o ID para a tag_nova

                if tag_nova not in current_user.interesses:
                    current_user.interesses.append(tag_nova)

                tags_para_analisar.append(tag_nova)  # Analisa o termo novo criado da rua

        # EXECUTA O COMMIT PRINCIPAL AQUI!
        # Dados gravados e consolidados na tabela intermediária 'usuarios_interesses'
        database.session.commit()

        # =====================================================================
        # 🔥 GATILHO DOS 5 AUTOMÁTICO (Inteligência Coletiva do FeedIn)
        # =====================================================================
        # Remove duplicados da nossa lista de análise para rodar o SQL uma vez por tag
        tags_unicas = set(tags_para_analisar)

        for tag in tags_unicas:
            # Só avaliamos termos que ainda estão na fila de espera ('pendente')
            if tag.status == 'pendente':
                # .buscar_total_seguidores() usa o .count() direto no banco que você já programou na Model!
                total_seguidores_reais = tag.buscar_total_seguidores()

                if total_seguidores_reais >= 5:
                    tag.status = 'homologado'
                    tag.data_homologacao = datetime.now(timezone.utc)
                    tag.visivel_usuario = True
                    tag.visivel_negocio = False  # Continua comercialmente seguro até o Admin dar um Pai

        # Se alguma tag foi promovida a homologada, salva a mudança de status
        database.session.commit()
        # =====================================================================

        # 4. Validação de Nível (Agora o banco de dados está 100% atualizado)
        total_atual = current_user.interesses.count()
        nivel_antes = current_user.nivel_acesso

        if nivel_antes < 10 and total_atual >= 10:
            processar_mudanca_nivel(current_user, 10)
            database.session.commit()  # Commit da mudança de nível
            flash("Bem-vindo ao FeedIn.", "success")
            return redirect(url_for('feed'))

        elif nivel_antes < 10:
            flash(f"Interesses salvos! Selecione mais {10 - total_atual} para liberar seu acesso.", "info")
            return redirect(url_for('configuracoes', aba='preferencias'))

        else:
            flash("Suas preferências foram atualizadas com sucesso.", "success")
            return redirect(url_for('configuracoes', aba='preferencias'))

    except Exception as e:
        database.session.rollback()
        print(f"DEBUG SALVAR PREFS (Erro Real): {str(e)}")
        import traceback;
        traceback.print_exc()
        flash("Erro ao salvar preferências. Tente novamente.", "danger")
        return redirect(url_for('configuracoes', aba='preferencias'))


@current_app.route("/remover-interesse/<int:id_interesse>", methods=["POST"])
@login_required
def remover_interesse(id_interesse):
    interesse = Taxonomia.query.get_or_404(id_interesse)

    # 1. Verificamos se ele já está no limite mínimo
    if len(current_user.interesses) <= 5:
        return jsonify({
            "status": "erro",
            "msg": "Para garantir a qualidade das conexões, você deve manter no mínimo 5 gostos configurados."
        }), 400

    # 2. Se tiver mais de 5, procede com a remoção
    if interesse in current_user.interesses:
        current_user.interesses.remove(interesse)
        database.session.commit()
        return jsonify({
            "status": "sucesso",
            "total": len(current_user.interesses)
        })

    return jsonify({"status": "erro", "msg": "Interesse não encontrado"}), 404


@current_app.route('/admin/taxonomia/remover_raiz/<int:pai_id>/<int:raiz_id>', methods=['POST'])
@login_required
def admin_remover_pai_raiz(pai_id, raiz_id):
    try:
        termo_pai = Taxonomia.query.get(pai_id)
        termo_raiz = Taxonomia.query.get(raiz_id)

        if not termo_pai or not termo_raiz:
            return jsonify({'success': False, 'error': 'Termos não localizados no banco.'}), 404

        # Quebra o relacionamento na tabela polimórfica (taxonomia_conexoes)
        if termo_raiz in termo_pai.contextos:
            termo_pai.contextos.remove(termo_raiz)
        elif termo_pai in termo_raiz.contextos:
            termo_raiz.contextos.remove(termo_pai)

        database.session.commit()
        return jsonify({'success': True})

    except Exception as e:
        database.session.rollback()
        print(f"ERRO API REMOVER VÍNCULO: {str(e)}")
        return jsonify({'success': False, 'error': str(e)}), 500


@current_app.route("/declinar-conexao/<int:id_conexao>", methods=["POST"])
@login_required
def declinar_conexao(id_conexao):
    conexao = Conexoes.query.get_or_404(id_conexao)

    # SEGURANÇA: Apenas o destinatário (quem recebeu) pode "recusar"
    # ou o remetente pode "cancelar" a própria solicitação
    if current_user.id in [conexao.id_destinatario, conexao.id_remetente]:
        try:
            # Em vez de delete, fazemos o update
            conexao.status = 'recusado'
            conexao.data_recusa = datetime.now(timezone.utc)

            database.session.commit()
            flash("Solicitação arquivada.", "info")
        except Exception as e:
            database.session.rollback()
            flash("Erro ao processar a ação.", "danger")
            print(f"Erro no declínio: {e}")
    else:
        flash("Você não tem permissão para alterar esta conexão.", "danger")

    return redirect(url_for('dashboard', aba='conexoes'))


def obter_sugestoes_pioneiras(usuario_atual):
    # =================================================================
    # BARREIRA DE ENTRADA: Se o usuário for totalmente novo e zerado,
    # não há chaves de afinidade. Retorna vazio imediatamente!
    # =================================================================
    meus_grupos_ids = [m.id_grupo for m in usuario_atual.membros_grupos]
    minhas_prefs = usuario_atual.interesses.all()
    meus_locais_ids = [v.local_id for v in usuario_atual.vinculos]

    if not meus_grupos_ids and not minhas_prefs and not meus_locais_ids:
        print(f"📌 [MOTOR SUGESTÕES] Usuário {usuario_atual.id} está zerado. Nenhuma sugestão gerada.")
        return [] # Retorno limpo e seguro

    # 1. Automação de Rigor (Mantido)
    total_pioneiros = Usuario.query.filter(Usuario.nivel_acesso >= 10).count()
    modo_rigoroso = current_app.config.get('MODO_PRODUCAO') or (total_pioneiros > 100)

    # 2. Lista de Exclusão (Mantido performático)
    relacoes_existentes = Conexoes.query.filter(
        (Conexoes.id_remetente == usuario_atual.id) |
        (Conexoes.id_destinatario == usuario_atual.id)
    ).all()

    ids_bloqueados = []
    for c in relacoes_existentes:
        if c.id_remetente != usuario_atual.id:
            ids_bloqueados.append(c.id_remetente)
        if c.id_destinatario != usuario_atual.id:
            ids_bloqueados.append(c.id_destinatario)

    ids_bloqueados.append(usuario_atual.id)
    ids_bloqueados = list(set(ids_bloqueados))

    # 3. Coleta de IDs (Interesses e seus Pais)
    minhas_prefs_ids = [int(p.id) for p in minhas_prefs]

    ids_meus_pais = []
    for p in minhas_prefs:
        ids_meus_pais.extend([int(pai.id) for pai in p.contextos])

    busca_total_ids = list(set(minhas_prefs_ids + ids_meus_pais))

    # 4. A QUERY (Protegida contra listas vazias)
    possiveis_conexoes = (Usuario.query
                          .outerjoin(MembroGrupo)
                          .options(
                                database.joinedload(Usuario.perfil),
                                database.joinedload(Usuario.membros_grupos)
                          )
                          .filter(or_(Usuario.nivel_acesso >= 10, Usuario.is_pioneiro == True))
                          .filter(~Usuario.id.in_(ids_bloqueados))
                          .filter(
                                or_(
                                    Usuario.membros_grupos.any(MembroGrupo.id_grupo.in_(meus_grupos_ids)) if meus_grupos_ids else False,
                                    Usuario.interesses.any(Taxonomia.id.in_(busca_total_ids)) if busca_total_ids else False
                                )
                          )
                          .distinct()
                          .limit(15)
                          .all())

    # 5. Processamento dos Cards (Com validação estrita de afinidade)
    sugestoes_finais = []

    for outro in possiveis_conexoes:
        amigo_ponte = usuario_atual.get_amigo_em_comum(outro)

        if modo_rigoroso and not amigo_ponte:
            if total_pioneiros > 20:
                continue

        # Lógica de Interesses em Comum
        interesses_comum_nomes = [p.nome for p in outro.interesses.all() if p.id in minhas_prefs_ids]

        # Lógica de Locais
        locais_comum = [v.local.nome for v in outro.vinculos if v.local_id in meus_locais_ids]
        locais_unicos = list(set(locais_comum))

        # Se a query trouxe o usuário por causa de um grupo em comum, mas ele não tem
        # nem amigo_ponte, nem interesses e nem locais comuns, avaliamos se vale sugerir
        if not amigo_ponte and not interesses_comum_nomes and not locais_unicos:
            continue

        # Cálculo de Peso para o Ranking
        calculo_peso = (len(locais_unicos) * 10) + (len(interesses_comum_nomes) * 5)
        if amigo_ponte:
            calculo_peso += 20

        sugestoes_finais.append({
            'usuario': outro,
            'motivo': f"Conhece {amigo_ponte.username}" if amigo_ponte else ("Locais em comum" if locais_unicos else "Interesses em comum"),
            'amigo_ponte': amigo_ponte,
            'preferencias': interesses_comum_nomes[:3],
            'total_restante_prefs': max(0, len(interesses_comum_nomes) - 3),
            'locais': locais_unicos,
            'total_locais': len(locais_unicos),
            'peso': calculo_peso
        })

    return sorted(sugestoes_finais, key=lambda x: x['peso'], reverse=True)


def obter_sugestoes_carrossel(usuario_atual):
    # =================================================================
    # TRAVA DE RELEVÂNCIA: Se o usuário não pontuou NADA, o carrossel
    # fica estritamente vazio para disparar a experiência do Tour Guiado.
    # =================================================================
    contagem_preferencias = usuario_atual.interesses.count()
    # Ajuste o nome do relacionamento de vínculos/memórias se for diferente no seu model
    contagem_memorias = len(usuario_atual.vinculos) if hasattr(usuario_atual, 'vinculos') else 0

    if contagem_preferencias == 0 and contagem_memorias == 0:
        print(f"📌 [CARROSSEL] Usuário {usuario_atual.id} sem chaves de afinidade. Retornando lista vazia.")
        return []

    # --- FLUXO NORMAL (Se o usuário já tiver dados cadastrados) ---
    bloqueados = ids_bloqueados_pelo_usuario(usuario_atual)

    # Pega 15 candidatos para filtrar os 10 melhores
    possiveis = Usuario.query.filter(or_(Usuario.nivel_acesso >= 10, Usuario.is_pioneiro == True)) \
        .filter(~Usuario.id.in_(bloqueados)) \
        .limit(15).all()

    processados = processar_dados_conexoes(usuario_atual, possiveis)
    return sorted(processados, key=lambda x: x['peso'], reverse=True)[:10]


def ids_bloqueados_pelo_usuario(usuario_atual):
    """
    Retorna uma lista de IDs que não devem aparecer em sugestões:
    O próprio usuário, amigos atuais e conexões pendentes.
    """
    # 1. Já começa com o ID do próprio usuário
    bloqueados = [usuario_atual.id]

    # 2. Busca conexões (qualquer status: aceito ou pendente)
    relacoes = Conexoes.query.filter(
        (Conexoes.id_remetente == usuario_atual.id) |
        (Conexoes.id_destinatario == usuario_atual.id)
    ).all()

    for r in relacoes:
        if r.id_remetente != usuario_atual.id:
            bloqueados.append(r.id_remetente)
        if r.id_destinatario != usuario_atual.id:
            bloqueados.append(r.id_destinatario)

    return list(set(bloqueados))  # Remove duplicatas por segurança


def processar_dados_conexoes(usuario_atual, lista_usuarios):
    """
    Transforma uma lista de objetos Usuario em um dicionário
    com pesos, interesses em comum e locais compartilhados.
    """
    sugestoes_finais = []

    # Cache dos dados do usuário atual para comparação rápida
    minhas_prefs_ids = [p.id for p in usuario_atual.interesses]
    meus_locais_ids = [v.local_id for v in usuario_atual.vinculos]

    for outro in lista_usuarios:
        # 1. Verifica amigo em comum (Ponte)
        amigo_ponte = usuario_atual.get_amigo_em_comum(outro)

        # 2. Interesses em comum
        interesses_comum_nomes = [p.nome for p in outro.interesses.all() if p.id in minhas_prefs_ids]

        # 3. Locais em comum
        locais_comum = [v.local.nome for v in outro.vinculos if v.local_id in meus_locais_ids]
        locais_unicos = list(set(locais_comum))

        # 4. Cálculo de Peso (Ranking)
        # Locais valem 10, Interesses valem 5, Amigo em comum vale 20
        calculo_peso = (len(locais_unicos) * 10) + (len(interesses_comum_nomes) * 5)
        if amigo_ponte:
            calculo_peso += 20

        sugestoes_finais.append({
            'usuario': outro,
            'motivo': f"Conhece {amigo_ponte.username}" if amigo_ponte else "Interesses em comum",
            'amigo_ponte': amigo_ponte,
            'preferencias': interesses_comum_nomes[:3],  # Mostra só os 3 primeiros no card
            'total_restante_prefs': max(0, len(interesses_comum_nomes) - 3),
            'locais': locais_unicos,
            'total_locais': len(locais_unicos),
            'peso': calculo_peso
        })

    return sugestoes_finais


def obter_todas_sugestoes_aba(usuario_atual):
    bloqueados = ids_bloqueados_pelo_usuario(usuario_atual)
    # Sem limit agressivo para a aba ser completa
    possiveis = Usuario.query.filter(or_(Usuario.nivel_acesso >= 10, Usuario.is_pioneiro == True)) \
        .filter(~Usuario.id.in_(bloqueados)).all()

    processados = processar_dados_conexoes(usuario_atual, possiveis)
    # Na aba, talvez você queira ordenar por peso também, ou por nome
    return sorted(processados, key=lambda x: x['peso'], reverse=True)


@current_app.route("/declinar-sugestao/<int:id_alvo>", methods=["POST"])
@login_required
def declinar_sugestao(id_alvo):
    # Aqui você pode salvar em uma tabela de 'ignorado'
    # ou simplesmente não fazer nada, já que o HTMX vai deletar o card da tela.
    return "", 200 # Retorna vazio com status OK para o HTMX deletar o elemento


@current_app.route("/conectar-pioneiro/<int:id_destinatario>", methods=["POST"])
@login_required
def conectar_pioneiro(id_destinatario):
    # Lógica de banco de dados
    conexao_existente = Conexoes.query.filter(
        ((Conexoes.id_remetente == current_user.id) & (Conexoes.id_destinatario == id_destinatario)) |
        ((Conexoes.id_remetente == id_destinatario) & (Conexoes.id_destinatario == current_user.id))
    ).first()

    if not conexao_existente:
        nova = Conexoes(id_remetente=current_user.id, id_destinatario=id_destinatario, status='pendente')
        database.session.add(nova)
        database.session.commit()
        # O flash aqui só será visto se a página recarregar (sem HTMX)
        flash("Reconhecimento enviado!", "success")

    # Verificação HTMX
    if request.headers.get('HX-Request'):
        return f'''
                <div class="col-12 col-md-6 col-xl-4">
                    <div class="card border-0 shadow-sm rounded-4 h-100 bg-light opacity-75">
                        <div class="card-body d-flex align-items-center justify-content-center">
                            <div class="text-center">
                                <i class="bi bi-send-check-fill text-primary fs-2"></i>
                                <p class="small fw-bold mb-0">Reconhecimento enviado!</p>
                            </div>
                        </div>
                    </div>
                </div>
        ''' # <--- AS ASPAS QUE FALTAVAM AQUI

    # Retorno padrão para requisições normais
    return redirect(url_for('dashboard', aba='conexoes', tab='sugestoes'))


@current_app.route("/boas-vindas-pioneiros")
@login_required
def exibir_sugestoes_pioneiros():
    sugestoes = obter_sugestoes_pioneiras(current_user)

    # Se por acaso não houver ninguém com afinidade ainda (base vazia),
    # manda direto para a homepage para não travar o usuário
    if not sugestoes:
        return redirect(url_for('dashboard'))

    return render_template("sugestoes_pioneiros.html", sugestoes=sugestoes)


def buscar_afinidades_por_fiador(usuario, tag_nome):
    # 1. Identificar quem são os SEUS amigos diretos (seus fiadores)
    # Filtramos conexões onde o usuário é remetente ou destinatário
    conexoes_usuario = Conexoes.query.filter(
        (Conexoes.status == 'aceito') &
        ((Conexoes.id_remetente == usuario.id) | (Conexoes.id_destinatario == usuario.id))
    ).all()

    meus_amigos_ids = [c.id_remetente if c.id_remetente != usuario.id else c.id_destinatario
                       for c in conexoes_usuario]

    # 2. Buscar usuários com a mesma tag que NÃO são seus amigos diretos
    sugestoes = Usuario.query.join(Usuario.interesses).filter(
        Taxonomia.nome == tag_nome,
        Usuario.id != usuario.id,
        Usuario.id.notin_(meus_amigos_ids)
    ).all()

    # 3. Validar Afinidade (Existe um fiador/amigo em comum?)
    afinidades_validadas = []

    for potencial_amigo in sugestoes:
        # Buscamos os amigos deste 'potencial_amigo'
        conexoes_potencial = Conexoes.query.filter(
            (Conexoes.status == 'aceito') &
            ((Conexoes.id_remetente == potencial_amigo.id) | (Conexoes.id_destinatario == potencial_amigo.id))
        ).all()

        ids_amigos_do_potencial = [c.id_remetente if c.id_remetente != potencial_amigo.id else c.id_destinatario
                                   for c in conexoes_potencial]

        # Interseção: Algum amigo dele está na MINHA lista de amigos?
        amigos_em_comum = set(meus_amigos_ids).intersection(set(ids_amigos_do_potencial))

        if amigos_em_comum:
            # Se houver interseção, a afinidade é validada por um 'fiador' real
            # Você pode até guardar quem é o fiador se quiser exibir: "Fulano também é amigo de Carlos"
            afinidades_validadas.append(potencial_amigo)

    return afinidades_validadas


@current_app.route('/sugerir_preferencia', methods=['POST'])
@login_required
def sugerir_preferencia():
    nome_sugerido = request.form.get('nome').strip().capitalize()

    # Verifica se já existe (mesmo não verificada)
    existente = Taxonomia.query.filter_by(nome=nome_sugerido).first()

    if not existente:
        nova = Taxonomia(
            nome=nome_sugerido,
            status="Pendente",
            data_criacao=datetime.now(fuso_sp),
            contagem_uso=1,
            visivel_usuario=1,
            visivel_negocio=1
        )

        database.session.add(nova)
        database.session.commit()
        return jsonify({"status": "sucesso", "msg": "Sugestão enviada!"})

    return jsonify({"status": "existe", "msg": "Esta preferência já está em análise."})


@current_app.route('/api/busca_taxonomia')
@login_required
def busca_taxonomia():
    termo = request.args.get('q', '').strip()
    if len(termo) < 2:
        return jsonify([])

    # Buscamos na sua tabela Taxonomia
    # Filtramos por visibilidade e pelo que o usuário está digitando
    resultados = Taxonomia.query.filter(
        Taxonomia.nome.ilike(f'%{termo}%'),
        Taxonomia.visivel_usuario == True
    ).order_by(Taxonomia.contagem_uso.desc()).limit(10).all()

    return jsonify([{'id': r.id, 'text': r.nome} for r in resultados])


def registrar_uso_preferencia(preferencia_obj):
    """
    Lógica que automatiza a verificação baseada no uso coletivo.
    """
    if not preferencia_obj.verificado:
        preferencia_obj.contador_uso += 1

        # A REGRA DE OURO: 10 Cliques = Oficialização Automática
        if preferencia_obj.contador_uso >= 10:
            preferencia_obj.verificado = True
            # Aqui você poderia até disparar um log: "Preferência X se tornou oficial!"

    database.session.commit()

# Exemplo de como você consultaria isso no Admin
def get_arvore_completa():
    # Busca apenas os grandes grupos (pais de todos)
    raizes = Taxonomia.query.filter(~Taxonomia.contextos.any()).all()
    return raizes


# Função para busca de patrocinador para estratégia de marketing
def obter_patrocinador_contextual(categoria_alvo):
    # Busca um local aleatório que combine com a categoria
    patrocinador = Local.query.filter_by(
        categoria=categoria_alvo,
        verificado=True
    ).order_by(func.random()).first()

    # Conta quantos outros existem para o seu "+X"
    total_na_categoria = Local.query.filter_by(categoria=categoria_alvo).count()

    return patrocinador, (total_na_categoria - 1 if total_na_categoria > 0 else 0)

# escolhe qual patrocinador tem prioridade na exibição do anúncio
def obter_destaque_comercial(categoria_alvo):
    # 1. Busca APENAS quem tem o plano de marketing ativo para essa categoria
    parceiro = Local.query.filter_by(
        categoria=categoria_alvo,
        plano_marketing='patrocinado',
        verificado=True
    ).order_by(func.random()).first()

    # 2. Conta quantos outros parceiros (não o total geral) existem no mesmo plano
    outros_parceiros = Local.query.filter(
        Local.categoria == categoria_alvo,
        Local.plano_marketing == 'patrocinado',
        Local.id != (parceiro.id if parceiro else 0)
    ).count()

    return parceiro, outros_parceiros

@current_app.context_processor
def inject_publicidade_fn():
    return dict(obter_publicidade_contextual=obter_publicidade_contextual)


# Para que o Admin consiga moderar com eficiência, a rota precisa registrar quem sugeriu, criando um vínculo de confiança.
@current_app.route('/sugerir_local', methods=['POST'])
@login_required
def sugerir_local():
    # Coleta os dados que o usuário preencheu no "formulário de emergência"
    nome = request.form.get('nome')
    logradouro = request.form.get('logradouro')
    bairro = request.form.get('bairro')
    cidade = request.form.get('cidade', 'Piracicaba')
    estado = request.form.get('estado', 'SP')

    # NÚCLEO MULTITEMPORAL: Captura o ID relacional da Época e a lembrança opcional
    id_epoca = request.form.get('id_epoca')
    experiencia_usuario = request.form.get('experiencia_usuario', '').strip()

    # Validação básica de segurança
    if not nome or not bairro:
        return jsonify({"status": "erro", "message": "Nome e Bairro são obrigatórios"}), 400

    try:
        from feedin.models import Local, VinculoUsuarioLocal, UsuarioLocalEpoca, AtividadeLocal, Epoca
        from datetime import datetime, timezone

        novo_local = Local(
            nome=nome,
            logradouro=logradouro,
            bairro=bairro,
            cidade=cidade,
            estado=estado,
            verificado=False,  # Cai na fila do Admin
            id_indicador=current_user.id
        )

        database.session.add(novo_local)

        # =================================================================
        # AJUSTE CIRÚRGICO: FLUSH & AUTO-SEGUIR + ENGENHARIA TEMPORAL
        # =================================================================
        # O flush força o SQLAlchemy a obter o ID do 'novo_local' do banco
        database.session.flush()

        # 1. Cria o vínculo explícito tradicional unindo o criador ao novo local
        vinculo_auto = VinculoUsuarioLocal(
            usuario_id=current_user.id,
            local_id=novo_local.id,
            experiencia="Adicionado automaticamente aos meus locais frequentados."
        )
        database.session.add(vinculo_auto)

        # 2. Conecta a Época na tabela de relacionamento do Grafo (Coleta Ativa)
        if id_epoca and id_epoca.isdigit():
            novo_vinculo_epoca = UsuarioLocalEpoca(
                id_usuario=current_user.id,
                id_local=novo_local.id,
                id_epoca=int(id_epoca)
            )
            database.session.add(novo_vinculo_epoca)

            # 3. Alimenta a AtividadeLocal para manter o histórico de interações do Feed
            epoca_obj = Epoca.query.get(id_epoca)
            periodo_texto = epoca_obj.nome_exibicao if epoca_obj else "Perímetro Histórico"

            novo_vinculo_atividade = AtividadeLocal(
                nome="Memória de Vínculo",
                id_criador=current_user.id,
                id_local=novo_local.id,
                periodo_estimado=periodo_texto,  # Garante o texto para compatibilidade de views antigas
                descricao=experiencia_usuario if experiencia_usuario else f"Registrou este local na época de {periodo_texto}",
                data_criacao=datetime.now(timezone.utc)
            )
            database.session.add(novo_vinculo_atividade)
            print(f"🧠 [Grafo Conectado] Local {novo_local.id} amarrado à época {id_epoca} por {current_user.username}")
        # =================================================================

        # Salva o Local, os Vínculos e o Grafo de uma só vez (Operação Atômica)
        database.session.commit()

        # O segredo: retornar o ID para o front-end já usar na próxima etapa
        return jsonify({
            "status": "sucesso",
            "local_id": novo_local.id,
            "nome": novo_local.nome
        })
    except Exception as e:
        database.session.rollback()
        print(f"❌ ERRO NO AUTO-SEGUIR E VÍNCULO TEMPORAL AO SUGERIR LOCAL: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({"status": "erro", "message": str(e)}), 500


@current_app.route('/editar_local/<int:local_id>', methods=['GET', 'POST'])
@login_required
def editar_local(local_id):
    local = Local.query.get_or_404(local_id)

    # Definição clara dos papéis
    e_criador = (local.id_indicador == current_user.id)
    e_admin = (current_user.nivel_acesso == 9999)  # Ajuste para a sua validação de Admin

    # Se não for o criador nem admin, barra imediatamente
    if not e_criador and not e_admin:
        return jsonify({'status': 'erro', 'message': 'Permissão negada.'}), 403

    # Busca a atividade vinculada criada pelo autor original do local
    atividade = AtividadeLocal.query.filter_by(
        id_local=local.id,
        id_criador=local.id_indicador
    ).first()

    # ==========================================
    # FLUXO GET: Recupera os dados para o Modal
    # ==========================================
    if request.method == 'GET':
        dados = {
            'nome': local.nome,
            'logradouro': local.logradouro,
            'numero': local.numero,
            'bairro': local.bairro,
            'cep': local.cep,
            'telefone': local.telefone,
            'email': local.email,
            'esta_ativo': local.esta_ativo,
            'ano_displacement': local.ano_encerramento,
            'experiencia_usuario': atividade.descricao if atividade else "",

            # CHAVE ESTRATÉGICA: Passa um booleano para o Front-end saber
            # se deve aplicar o atributo 'readonly' ou 'disabled' no textarea
            'pode_editar_lembranca': e_criador
        }
        return jsonify({'status': 'sucesso', 'dados': dados})

    # ==========================================
    # FLUXO POST: Salva as alterações enviadas
    # ==========================================
    if request.method == 'POST':
        # REGRA 1: Dados cadastrais do Local (Criador ou Admin podem editar)
        local.nome = request.form.get('nome')
        local.logradouro = request.form.get('logradouro')
        local.numero = request.form.get('numero')
        local.bairro = request.form.get('bairro')
        local.cep = request.form.get('cep')
        local.telefone = request.form.get('telefone')
        local.email = request.form.get('email')
        local.esta_ativo = int(request.form.get('esta_ativo', 1))

        if local.esta_ativo == 0:
            local.ano_displacement = request.form.get('ano_displacement')
        else:
            local.ano_displacement = None

        # REGRA 2 (A TRAVA): Só processa a lembrança se o usuário atual for o criador original
        if e_criador:
            texto_lembranca = request.form.get('experiencia_usuario', '').strip()

            if atividade:
                # Atualiza a descrição e mantém o título alinhado se o nome do local mudou
                atividade.descricao = texto_lembranca
                atividade.nome = f"Lembrança de {local.nome}"
            elif texto_lembranca:
                # Se não havia lembrança inicial e o criador resolveu adicionar agora
                nova_atividade = AtividadeLocal(
                    nome=f"Lembrança de {local.nome}",
                    id_local=local.id,
                    id_criador=local.id_indicador,  # Permanece amarrado ao criador original
                    descricao=texto_lembranca
                )
                database.session.add(nova_atividade)

        # Se for APENAS ADMIN editando, o bloco 'if e_criador:' é completamente ignorado.
        # Mesmo que o front-end envie algo no campo por acidente, o back-end blinda a tabela.

        try:
            database.session.commit()
            return jsonify({'status': 'sucesso', 'message': 'Dados atualizados respeitando os níveis de autoria!'})
        except Exception as e:
            database.session.rollback()
            return jsonify({'status': 'erro', 'message': f'Erro técnico ao salvar: {str(e)}'}), 500


@current_app.route('/api/local/<int:local_id>/tags_ocultas')
@login_required
def tags_ocultas_local(local_id):
    try:

        # 1. Busca os posts ativos do local
        posts_do_local = Postagem.query.filter_by(id_local=local_id, ativo=True).all()
        if not posts_do_local:
            return jsonify([])

        # 2. Pega os IDs dos interesses do usuário logado
        interesses_usuario_ids = {tag.id for tag in current_user.interesses}

        tags_contagem = {}

        # 3. Usa o relacionamento REAL da sua Model: tags_afinidade
        for post in posts_do_local:
            if post.tags_afinidade:
                for tag in post.tags_afinidade:
                    if tag.id not in interesses_usuario_ids:
                        if tag.id not in tags_contagem:
                            tags_contagem[tag.id] = {
                                'id': tag.id,
                                'nome': tag.nome,
                                'categoria': tag.categoria or 'Gosto',
                                'total': 0
                            }
                        tags_contagem[tag.id]['total'] += 1

        # 4. Ordenação Alfabética pura
        lista_ordenada = sorted(tags_contagem.values(), key=lambda x: x['nome'].lower())
        return jsonify(lista_ordenada)

    except Exception as e:
        print(f"\n[ERRO CRÍTICO] {str(e)}")
        return jsonify({'erro': str(e)}), 500


@current_app.route('/api/seguir_tag_direto/<int:tag_id>', methods=['POST'])
@login_required
def seguir_tag_direto(tag_id):
    try:

        tag = Taxonomia.query.get_or_404(tag_id)

        if tag not in current_user.interesses:
            current_user.interesses.append(tag)
            database.session.commit()
            return jsonify({'sucesso': True, 'mensagem': f'Agora você segue #{tag.nome}!'})

        return jsonify({'sucesso': False, 'mensagem': 'Você já segue este tema.'})
    except Exception as e:
        database.session.rollback()
        print(f"[ERRO FEEDIN] Falha ao seguir tag: {str(e)}")
        return jsonify({'sucesso': False, 'mensagem': 'Erro ao salvar interesse.'}), 500


@current_app.route('/salvar_grupo_social', methods=['POST', 'GET'])
@login_required
def salvar_grupo_social():
    local_id = request.form.get('local_id')
    nome_digitado = request.form.get('nome', '').strip()
    nome_oficial = request.form.get('nome_oficial', '').strip()
    periodo = request.form.get('periodo_referencia')
    experiencia = request.form.get('experiencia_usuario', '').strip()

    esta_ativo_form = request.form.get('esta_ativo') == '1'
    ano_fim = request.form.get('ano_encerramento') if not esta_ativo_form else None

    try:
        # 1. Definição do Local
        if local_id and local_id != "":
            local_alvo = Local.query.get(local_id)
        else:
            nome_final = nome_oficial if nome_oficial else nome_digitado
            local_alvo = Local(
                nome=nome_final,
                logradouro=request.form.get('logradouro', '').strip(),
                bairro=request.form.get('bairro', '').strip(),
                cidade=request.form.get('cidade', 'Piracicaba'),
                id_indicador=current_user.id,
                esta_ativo=esta_ativo_form,
                ano_encerramento=ano_fim,
                status_operacional='pendente'
            )
            database.session.add(local_alvo)
            database.session.flush()

        # 2. Vínculo e Atividade
        vinculo_existente = VinculoUsuarioLocal.query.filter_by(
            usuario_id=current_user.id, local_id=local_alvo.id
        ).first()

        if not vinculo_existente:
            vinculo = VinculoUsuarioLocal(
                usuario_id=current_user.id,
                local_id=local_alvo.id,
                experiencia=periodo
            )
            database.session.add(vinculo)

        atividade = AtividadeLocal(
            nome=f"Memória em {local_alvo.nome}",
            id_local=local_alvo.id,
            id_criador=current_user.id,
            descricao=experiencia,
            periodo_estimado=periodo
        )
        database.session.add(atividade)

        # 3. Lógica de Promoção (Checklist de Onboarding)
        # Requisito: 5 Lugares + 10 Interesses (Tags da Taxonomia) + LGPD
        # Nota: Ajuste 'interesses_escolhidos' para o nome da relação no seu Model Usuario
        total_lugares = len(current_user.vinculos)
        # total_tags = current_user.interesses_escolhidos.count()

        if total_lugares >= 5 and current_user.aceite_lgpd:
                flash("Identidade Validada!", "success")

        database.session.commit()
        flash("Memória guardada com sucesso!", "success")

    except Exception as e:
        database.session.rollback()
        flash(f"Erro ao salvar: {str(e)}", "danger")

    return redirect(url_for('get_perfil', id_usuario=current_user.id, aba='memorias'))


@current_app.route('/excluir_memoria/<int:id_vinculo>')
@login_required
def excluir_memoria(id_vinculo):
    vinculo = VinculoUsuarioLocal.query.get_or_404(id_vinculo)

    if vinculo.usuario_id != current_user.id:
        return redirect(url_for('index'))

    try:
        # Remove a atividade ligada a este vínculo
        AtividadeLocal.query.filter_by(
            id_local=vinculo.local_id,
            id_criador=current_user.id
        ).delete()

        database.session.delete(vinculo)
        database.session.commit()
        flash("Registro removido.", "info")
    except:
        database.session.rollback()

    return redirect(url_for('get_perfil', id_usuario=current_user.id, aba='memorias'))


@current_app.route('/editar_memoria/<int:id_vinculo>', methods=['POST'])
@login_required
def editar_memoria(id_vinculo):
    vinculo = VinculoUsuarioLocal.query.get_or_404(id_vinculo)

    # Proteção: só o dono edita
    if vinculo.usuario_id != current_user.id:
        flash("Acesso não autorizado.", "danger")
        return redirect(url_for('index'))

    try:
        # 1. Atualiza Época no Vínculo
        vinculo.experiencia = request.form.get('periodo_referencia')

        # 2. Atualiza Relato na Atividade correspondente
        atividade = AtividadeLocal.query.filter_by(
            id_local=vinculo.local_id,
            id_criador=current_user.id
        ).first()

        if atividade:
            atividade.descricao = request.form.get('experiencia_usuario', '').strip()
            atividade.periodo_estimado = vinculo.experiencia

        # 3. Atualiza dados do Local (Se for o indicador original)
        # Nota: Só permitimos mudar endereço se o local ainda estiver 'pendente'
        if vinculo.local.id_indicador == current_user.id and vinculo.local.status_operacional == 'pendente':
            vinculo.local.logradouro = request.form.get('logradouro', '').strip()
            vinculo.local.bairro = request.form.get('bairro', '').strip()
            vinculo.local.esta_ativo = request.form.get('esta_ativo') == '1'

        database.session.commit()
        flash("Memória atualizada!", "success")

    except Exception as e:
        database.session.rollback()
        flash("Erro ao atualizar.", "danger")

    return redirect(url_for('get_perfil', id_usuario=current_user.id, aba='memorias'))


def buscar_conexoes_por_local_com_fiador(usuario_carlos):
    # 1. Pegamos os IDs e as Épocas que o Carlos viveu
    meus_vinculos = {v.local_id: v.experiencia for v in usuario_carlos.vinculos}
    meus_locais_ids = list(meus_vinculos.keys())

    # 2. Busca otimizada: Já trazemos os usuários e seus vínculos num só "join"
    # Adicionamos uma condição de época para dar prioridade ou filtrar
    potenciais = (Usuario.query
                  .join(VinculoUsuarioLocal)
                  .filter(VinculoUsuarioLocal.local_id.in_(meus_locais_ids))
                  .filter(Usuario.id != usuario_carlos.id)
                  .all())

    sugestoes_com_sentido = []

    for candidato in potenciais:
        # Checa se bateram as épocas (Isso é o resgate de memória!)
        vinculos_comuns = [v for v in candidato.vinculos if v.local_id in meus_locais_ids]

        mesma_epoca = any(v.experiencia == meus_vinculos.get(v.local_id) for v in vinculos_comuns)

        # O Fiador vira um "Bônus" ou um validador, não necessariamente uma trava total
        fiador = usuario_carlos.get_amigo_em_comum(candidato)

        if fiador or mesma_epoca:
            sugestoes_com_sentido.append({
                "candidato": candidato,
                "fiador": fiador,
                "mesma_epoca": mesma_epoca,
                "vinculos": vinculos_comuns,
                "score": 100 if (fiador and mesma_epoca) else 50
            })

    # Ordena por quem tem mais chance de ser uma conexão real
    return sorted(sugestoes_com_sentido, key=lambda x: x['score'], reverse=True)

def incrementar_uso_taxonomia(termo_id):
    termo = Taxonomia.query.get(termo_id)
    termo.contagem_uso += 1

    if termo.status == 'pendente' and termo.contagem_uso >= 5:
        termo.status = 'homologado'
        termo.data_homologacao = datetime.now(timezone.utc)

    database.session.commit()


ARTES_CONVITE_CORE = {
    "cafeteria": {
        "titulo": "Cafeteria & Encontro",
        "imagem": "img/convites/cafeteria.jpg",
        "chamada": "para tomar um café, trocar ideia real e viver a cidade sem pressa",
    },
    "cultura": {
        "titulo": "Música, Cultura & Dança",
        "imagem": "img/convites/cultura.jpg",
        "chamada": "para compartilhar rolês, cultura, música e encontros que marcam",
    },
    "tech": {
        "titulo": "Tech, Eletrônicos & Foto",
        "imagem": "img/convites/tech.jpg",
        "chamada": "para conectar ideias, fotos, projetos e afinidades",
    },
    "esportes": {
        "titulo": "Esportes & Movimento",
        "imagem": "img/convites/esportes.jpg",
        "chamada": "para reunir a turma do movimento, treinos e vida ativa",
    },
    "pet": {
        "titulo": "Universo Pet",
        "imagem": "img/convites/pet.jpg",
        "chamada": "para reunir histórias, passeios e quem faz parte da nossa rotina pet",
    },
    "essencial": {
        "titulo": "Essencial",
        "imagem": "img/convites/essencial.jpg",
        "chamada": "para construir uma rede da vida real, sem rolagem vazia",
    },
}


@current_app.route('/gerar-convite', methods=['POST'])
@login_required
def gerar_convite():
    whatsapp_raw = request.form.get('whatsapp')
    nome_amigo = (request.form.get('nome_convidado') or "Amigo(a)").strip()
    arte_key = (request.form.get('arte_convite') or "essencial").strip().lower()
    if arte_key not in ARTES_CONVITE_CORE:
        arte_key = "essencial"

    # 1. Sanitização e padronização E.164 via utils.py
    numero_destino = sanitizar_whatsapp(whatsapp_raw)
    if not numero_destino:
        flash("Informe um número de WhatsApp válido com DDD (ex: 19999999999).", "warning")
        return redirect(url_for('dashboard', aba='conexoes', tab='pioneiro'))

    try:
        # 2. Verificação de Exclusividade / Validação de Reenvio
        numero_sem_ddi = (
            numero_destino[2:]
            if numero_destino.startswith('55') and len(numero_destino) in (12, 13)
            else None
        )

        convite_existente = Convite.query.filter_by(
            whatsapp_destino=numero_destino
        ).first()
        if not convite_existente and numero_sem_ddi:
            convite_existente = Convite.query.filter_by(
                whatsapp_destino=numero_sem_ddi
            ).first()
            if convite_existente:
                convite_existente.whatsapp_destino = numero_destino

        if convite_existente:
            if convite_existente.id_remetente == current_user.id:
                if convite_existente.status_onboarding:
                    flash(f"{nome_amigo} já concluiu o cadastro no FeedIn!", "success")
                    return redirect(url_for('dashboard', aba='conexoes', tab='pioneiro'))
                if hasattr(convite_existente, 'arte_convite'):
                    convite_existente.arte_convite = arte_key
                    database.session.commit()
                flash(f"Reenviando convite para {nome_amigo}!", "info")
            else:
                flash("Este número já recebeu um convite de outro membro do FeedIn.", "warning")
                return redirect(url_for('dashboard', aba='conexoes', tab='pioneiro'))
        else:
            novo_convite = Convite(
                id_remetente=current_user.id,
                whatsapp_destino=numero_destino,
                status_onboarding=False
            )
            if hasattr(novo_convite, 'arte_convite'):
                novo_convite.arte_convite = arte_key
            database.session.add(novo_convite)
            database.session.commit()

        # 3. Links do card e de cadastro
        info_arte = ARTES_CONVITE_CORE[arte_key]
        link_imagem = url_for('static', filename=info_arte['imagem'], _external=True)
        link_registro = url_for(
            'processar_convite_unificado',
            id_padrinho=current_user.id,
            arte=arte_key,
            _external=True
        )

        texto_base = (
            f"Olá {nome_amigo}! Estou no Core do FeedIn em Piracicaba "
            f"{info_arte['chamada']}.\n\n"
            f"Imagem do que nos une:\n"
            f"{link_imagem}\n\n"
            f"*Crie seu perfil para fazermos parte da rede*\n"
            f"{link_registro}"
        )

        whatsapp_url = f"https://api.whatsapp.com/send?phone={numero_destino}&text={quote(texto_base)}"
        return redirect(whatsapp_url)

    except Exception as e:
        database.session.rollback()
        print(f"\n💥 ERRO CRÍTICO NO FLUXO DE CONVITE: {str(e)}\n")
        flash("Erro ao processar o convite. Tente novamente.", "danger")
        return redirect(url_for('dashboard', aba='conexoes', tab='pioneiro'))


@current_app.route('/servir-foto-perfil/<int:usuario_id>')
def servir_foto_perfil(usuario_id):
    usuario = Usuario.query.get(usuario_id)  # Usamos get para não dar 404 se o usuário sumir

    # Pasta onde ficam as fotos (static/fotos_perfil)
    pasta_fotos = os.path.join(current_app.static_folder, 'fotos_perfil')

    # Se o usuário existe e tem foto gravada
    if usuario and usuario.foto_perfil:
        caminho_completo = os.path.join(pasta_fotos, usuario.foto_perfil)
        if os.path.exists(caminho_completo):
            return send_from_directory(pasta_fotos, usuario.foto_perfil)

    # Se cair aqui (usuário não existe, sem foto ou arquivo sumiu), serve a padrão.
    # IMPORTANTE: Garanta que a default.jpg esteja dentro de static/fotos_perfil
    return send_from_directory(pasta_fotos, 'default.jpg')


def enviar_email_nutricao(nome, email, interesse):
    # Dicionário de personalização baseado na escolha do formulário
    conteudos = {
        'afetivo': {
            'assunto': f'Suas memórias reais têm um novo lar, {nome}',
            'template': 'emails/nutricao_afetiva.html'
        },
        'social': {
            'assunto': 'Onde sua história cruza com a de outras pessoas?',
            'template': 'emails/nutricao_social.html'
        },
        'comercial': {
            'assunto': 'Negócios baseados em quem você realmente confia',
            'template': 'emails/nutricao_comercial.html'
        },
        'todos': {
            'assunto': 'Bem-vindo à sua vida integrada no FeedIn!',
            'template': 'emails/nutricao_completa.html'
        }
    }

    # Seleciona o conteúdo ou usa um padrão (fallback)
    info = conteudos.get(interesse, conteudos['todos'])

    # Rota que o botão dentro do e-mail vai acessar
    # Você pode passar o email via URL para preencher o form de cadastro automaticamente
    url_cadastro = url_for('newuser', _external=True)

    msg = Message(
        info['assunto'],
        sender=current_app.config.get('MAIL_USERNAME'),
        recipients=[email]
    )

    # Aqui renderizamos um HTML para o corpo do e-mail
    msg.html = render_template(
        info['template'],
        nome=nome,
        url_cadastro=url_cadastro
    )

    try:
        mail.send(msg)
        return True
    except Exception as e:
        print(f"Erro ao enviar e-mail de nutrição: {e}")
        return False


def estabelecer_vinculo_pioneiro(novo_usuario_id, id_pai, contexto_raw):
    """
    Processa o vínculo inicial de um usuário recém-cadastrado a partir de um convite.

    Fluxo de execução:
    1. Interpreta o parâmetro `contexto_raw` no formato '<tipo>_<id>' (ex: 'local_42' ou 'gosto_15').
    2. Caso seja 'local': cria o vínculo em `VinculoUsuarioLocal` e gera uma publicação festiva
       de chegada em `AtividadeLocal` vinculada ao padrinho (`id_pai`).
    3. Caso seja 'gosto': insere o novo usuário como participante da atividade/interesse referenciado.
    4. Marca o registro pendente na tabela `Convite` como concluído (`status_onboarding = True`).

    Args:
        novo_usuario_id (int): ID do usuário que acabou de concluir o cadastro.
        id_pai (int): ID do usuário que gerou o convite.
        contexto_raw (str): String identificadora da origem do convite (ex: 'local_10').
    """
    try:
        if not contexto_raw or "_" not in contexto_raw:
            return

        tipo, ref_id = contexto_raw.split('_')
        ref_id = int(ref_id)

        usuario_novo = Usuario.query.get(novo_usuario_id)
        pai = Usuario.query.get(id_pai)

        # 1. Se o contexto for LOCAL
        if tipo == 'local':
            local_obj = Local.query.get(ref_id)
            if local_obj and pai:
                novo_vinculo = VinculoUsuarioLocal(
                    usuario_id=novo_usuario_id,
                    local_id=ref_id,
                    experiencia="Convidado por um amigo pioneiro."
                )
                database.session.add(novo_vinculo)

                nova_memoria_feed = AtividadeLocal(
                    nome=f"Novo Membro em {local_obj.nome}",
                    id_local=ref_id,
                    id_criador=novo_usuario_id,
                    descricao=f"Acaba de chegar ao {local_obj.nome} através da rede de confiança de {pai.username}!",
                    periodo_estimado="Pioneiro"
                )
                database.session.add(nova_memoria_feed)

        # 2. Se o contexto for GOSTO
        elif tipo == 'gosto':
            gosto_obj = AtividadeLocal.query.get(ref_id)
            if gosto_obj and usuario_novo:
                gosto_obj.participantes.append(usuario_novo)

        # 3. Atualiza o convite
        convite = Convite.query.filter_by(id_remetente=id_pai, id_destinatario=None).first()
        if convite:
            convite.id_destinatario = novo_usuario_id
            convite.status_onboarding = True

        database.session.commit()
    except Exception as e:
        database.session.rollback()
        print(f"Erro ao estabelecer vínculo pioneiro: {e}")


@current_app.route('/configuracoes')
@login_required
def configuracoes():
    # 1. LÓGICA DE NAVEGAÇÃO
    aba_solicitada = request.args.get('aba')
    aba_ativa = aba_solicitada if aba_solicitada else 'perfil'

    if current_user.nivel_acesso < 10:
        if not current_user.foto_perfil or current_user.foto_perfil == 'default.jpg':
            aba_ativa = 'perfil'
        else:
            aba_ativa = 'preferencias'

    # 2. PREPARAÇÃO DOS FORMULÁRIOS
    from feedin.forms import FormPerfil, FormApelido
    # Carrega os dados existentes para o formulário de perfil
    form = FormPerfil(obj=current_user.perfil)
    form_apelido = FormApelido()

    # 3. CONVERSÃO DOS INTERESSES PARA JSON (O que o seu JS exige)
    # Pegamos os interesses do banco usando .all() por ser uma relação dinâmica
    interesses_atuais = current_user.interesses.all()

    lista_prefs = []
    for t in interesses_atuais:
        lista_prefs.append({
            'id': t.id,
            'nome': t.nome,
            'v_usu': bool(t.visivel_usuario),
            'v_neg': bool(t.visivel_negocio)
        })

    # Esta variável é a que o seu 'data-prefs' no HTML está procurando
    minhas_prefs_json = json.dumps(lista_prefs)

    # 4. CARGA DE TODAS AS TAGS (Para compatibilidade/outros usos)
    todas_tags = Taxonomia.query.filter_by(visivel_usuario=True).order_by(Taxonomia.nome.asc()).all()
    meus_interesses_ids = [t.id for t in interesses_atuais]

    # Dentro da sua rota def configuracoes():
    perfil_usuario = current_user.perfil

    return render_template("configuracoes.html",
        perfil=perfil_usuario,
        aba_ativa=aba_ativa,
        form=form,
        form_apelido=form_apelido,
        todas_tags=todas_tags,
        meus_interesses_ids=meus_interesses_ids,
        minhas_prefs_json=minhas_prefs_json  # <--- ESSA É A CHAVE DO SUCESSO
    )


# rota para exibição do perfil
@current_app.route("/perfil/<int:usuario_id>")
@login_required
def ver_perfil(usuario_id):
    user_alvo = Usuario.query.get_or_404(usuario_id)
    e_o_proprio = (current_user.id == user_alvo.id)

    # 1. BLINDAGEM TOTAL CONTRA AUTOFLUSH
    with database.session.no_autoflush:

        # Chamada dedicada à lógica de locais populares do usuário
        locais_seguidos = (
            database.session.query(Local, func.count(VinculoUsuarioLocal.id).label('total'))
            .join(VinculoUsuarioLocal, Local.id == VinculoUsuarioLocal.local_id)
            .filter(VinculoUsuarioLocal.usuario_id == usuario_id)
            .group_by(Local.id)
            .order_by(Local.nome.asc())  # Mantém a nossa ordem alfabética crucial para o Autocomplete!
            .all()
        )

        # UNIFAÇÃO DE QUERY: Uma única consulta resolve relacao e conexao_atual
        conexao_atual = Conexoes.query.filter(
            ((Conexoes.id_remetente == current_user.id) & (Conexoes.id_destinatario == user_alvo.id)) |
            ((Conexoes.id_remetente == user_alvo.id) & (Conexoes.id_destinatario == current_user.id))
        ).first()

        status_conexao = conexao_atual.status if conexao_atual else "nenhuma"
        sou_remetente = (conexao_atual.id_remetente == current_user.id) if conexao_atual else False

        # Memórias (Vínculos Usuario-Local antigos)
        memorias_alvo = VinculoUsuarioLocal.query.filter_by(usuario_id=usuario_id).order_by(
            VinculoUsuarioLocal.id.desc()).all()

        # Conexões Confirmadas (Amizades)
        conexoes_confirmadas = Conexoes.query.join(
            Usuario,
            or_(Usuario.id == Conexoes.id_remetente, Usuario.id == Conexoes.id_destinatario)
        ).join(
            Perfil, Usuario.id == Perfil.id_usuario
        ).filter(
            ((Conexoes.id_remetente == user_alvo.id) | (Conexoes.id_destinatario == user_alvo.id)),
            (Conexoes.status == 'aceito'),
            Usuario.id != user_alvo.id
        ).order_by(asc(Perfil.nome_completo)).all()

        # Afinidades de tags otimizada (Usa conjuntos de IDs rápidos em vez de objetos)
        # Garante compatibilidade caso o usuário logado seja do modelo de módulos conexos
        if hasattr(current_user, 'interesses') and current_user.interesses:
            minhas_tags_ids = [t.id for t in current_user.interesses]
        else:
            minhas_tags_ids = []
        tags_em_comum = [t for t in user_alvo.interesses if t.id in minhas_tags_ids]

        # Mapeamento completo dos locais do VISITANTE
        memorias_locais_vis = [m.local_id for m in
                               VinculoUsuarioLocal.query.filter_by(usuario_id=current_user.id).all()]
        grupos_ids_vis = [m.id_grupo for m in MembroGrupo.query.filter_by(id_usuario=current_user.id).all()]
        locais_negocio_vis = [l.id for l in Local.query.filter(
            (Local.id_empreendedor == current_user.id) | (Local.id_indicador == current_user.id)).all()]
        meus_locais_ids = list(set(memorias_locais_vis + grupos_ids_vis + locais_negocio_vis))

        locais_alvo_ids = [m.local_id for m in memorias_alvo]
        locais_comum_ids = set(meus_locais_ids) & set(locais_alvo_ids)

        # Signo
        s_nome, s_icone = (None, None)
        if user_alvo.perfil.data_nascimento:
            res = obter_signo(user_alvo.perfil.data_nascimento)
            s_nome, s_icone = res if res else (None, None)

        # =========================================================================
        # MOTOR DO MURAL DE POSTAGENS (CORRIGIDO: LIBERA SE SEGUIR QUALQUER UMA)
        # =========================================================================
        total_mural_bruto = Postagem.query.filter_by(id_usuario=usuario_id, ativo=True).count()
        tem_conexao_confirmada = (status_conexao == 'aceito')

        if e_o_proprio:
            postagens_permitidas = Postagem.query.options(joinedload(Postagem.autor)) \
                .filter_by(id_usuario=usuario_id, ativo=True) \
                .order_by(Postagem.data_criacao.desc()).all()

        elif not tem_conexao_confirmada:
            postagens_permitidas = Postagem.query.options(joinedload(Postagem.autor)) \
                .filter_by(id_usuario=usuario_id, ativo=True) \
                .order_by(Postagem.data_criacao.desc()).limit(2).all()

        else:
            # CORREÇÃO: Se o post não tem tag de afinidade, ele é livre para os amigos verem!
            post_sem_tag = ~Postagem.tags_afinidade.any()

            # Se o post TEM tags, o visitante precisa ter pelo menos UMA delas em seus interesses
            post_com_tag = Postagem.tags_afinidade.any(
                Taxonomia.id.in_(minhas_tags_ids)) if minhas_tags_ids else False

            postagens_permitidas = Postagem.query.options(joinedload(Postagem.autor)).filter(
                Postagem.id_usuario == usuario_id,
                Postagem.ativo == True,
                or_(post_sem_tag, post_com_tag)
            ).order_by(Postagem.data_criacao.desc()).all()

        # [BLINDAGEM] CONGELAMENTO IMEDIATO DOS IDs ANTES DA PUBLICIDADE MEXER NA SESSÃO
        locais_congelados = {p.id: p.id_local for p in postagens_permitidas if p.id_local}

        # =========================================================================
        # LÓGICA DE FILTRAGEM VIA TABELAS FÍSICAS (BLINDADA CONTRA AUTOFLUSH)
        # =========================================================================
        ids_posts_visiveis = [p.id for p in postagens_permitidas]

        posts_barrados_ids = [resultado[0] for resultado in database.session.query(Postagem.id).filter(
            Postagem.id_usuario == usuario_id,
            Postagem.ativo == True,
            ~Postagem.id.in_(ids_posts_visiveis) if ids_posts_visiveis else True
        ).all()]

        tags_do_visitante = [resultado[0] for resultado in database.session.query(
            usuarios_interesses.c.taxonomia_id
        ).filter(
            usuarios_interesses.c.usuario_id == current_user.id
        ).all()]

        if posts_barrados_ids:
            tags_nao_seguidas_ids = [resultado[0] for resultado in database.session.query(
                postagem_tags.c.taxonomia_id
            ).filter(
                postagem_tags.c.postagem_id.in_(posts_barrados_ids),
                ~postagem_tags.c.taxonomia_id.in_(tags_do_visitante) if tags_do_visitante else True
            ).distinct().all()]
        else:
            tags_nao_seguidas_ids = []

        if tags_nao_seguidas_ids:
            tags_nao_seguidas = (
                Taxonomia.query
                .filter(Taxonomia.id.in_(tags_nao_seguidas_ids))
                .order_by(Taxonomia.nome.asc())
                .all()
            )
        else:
            tags_nao_seguidas = []

         # Postagens com marcação
        if e_o_proprio or tem_conexao_confirmada:
            fotos_com_alvo = Postagem.query.join(Postagem.pessoas_marcadas) \
                .filter(Usuario.id == usuario_id, Postagem.ativo == True) \
                .order_by(Postagem.data_criacao.desc()).all()
        else:
            fotos_com_alvo = []

        # =========================================================================
        # 🎲 MOTOR DE PUBLICIDADE CONTEXTUAL CALIBRADO (25% CHANCE + ALTERNÂNCIA)
        # =========================================================================
        import random
        cards_de_respiro_restantes = 0

        # Flag para forçar a alternância de formato a cada exibição de anúncio
        # Começa sorteando True ou False para o primeiro flyer
        proximo_sera_flyer = random.choice([True, False])

        for post in postagens_permitidas:
            # Limpa qualquer resíduo anterior do objeto
            post.anuncio = None

            # Se houver respiros pendentes, força o card a ser 100% orgânico
            if cards_de_respiro_restantes > 0:
                cards_de_respiro_restantes -= 1
                continue

            # Se o respiro expirou, joga o dado calibrado em 25% de chance
            if random.random() < 0.25:
                anuncio_gerado = obter_publicidade_contextual(post, local_contexto_id=None)

                # Mantém o sorteio dinâmico caso retorne uma lista de variações
                if isinstance(anuncio_gerado, list) and len(anuncio_gerado) > 0:
                    anuncio_gerado = random.choice(anuncio_gerado)

                if anuncio_gerado:
                    # Injeta o anúncio no post
                    post.anuncio = anuncio_gerado

                    # --- A MÁGICA DA ALTERNÂNCIA AQUI ---
                    # Forçamos o objeto do anúncio a respeitar o carrossel de formatos
                    if proximo_sera_flyer:
                        # Se o anúncio veio sem URL de flyer por falta de cadastro no banco,
                        # garantimos que ele não quebre, mas se tiver, ele vai como Flyer.
                        if hasattr(post.anuncio, 'url_flyer') and post.anuncio.url_flyer:
                            # Mantém o comportamento de Flyer ativo para este post
                            pass
                        else:
                            # Fallback de segurança se o anunciante sorteado não tiver imagem
                            post.anuncio.url_flyer = None
                    else:
                        # Forçamos o apagamento temporário da url_flyer APENAS no objeto em memória
                        # deste post específico, obrigando o Jinja a renderizar o formato "Botão"
                        if hasattr(post.anuncio, 'url_flyer'):
                            post.anuncio.url_flyer = None

                    # Inverte a flag para o próximo anúncio ser do formato oposto
                    proximo_sera_flyer = not proximo_sera_flyer

                    # Ativa o isolamento tático: as próximas duas memórias serão limpas (respiro)
                    cards_de_respiro_restantes = 2
        # =========================================================================

        # 2. PREPARAÇÃO DO FORMULÁRIO (Mantido original)
        form_convite = FormConexao()

    from datetime import datetime, timedelta

    # 1. Definir o intervalo de 7 dias a partir de hoje
    hoje = datetime.now().date()
    fim_semana = hoje + timedelta(days=7)

    aniversariantes_dia = []
    aniversariantes_semana = []

    if current_user.is_authenticated and e_o_proprio:
        # 2. Buscar todas as conexões aceitas onde o usuário está envolvido
        conexoes_aceitas = Conexoes.query.filter(
            (Conexoes.status == 'aceito') &
            ((Conexoes.id_remetente == current_user.id) | (Conexoes.id_destinatario == current_user.id))
        ).all()

        # 3. Extrair o objeto do Amigo (o lado oposto da relação)
        amigos_ids = set()
        for cx in conexoes_aceitas:
            if cx.id_remetente == current_user.id:
                amigos_ids.add(cx.id_destinatario)
            else:
                amigos_ids.add(cx.id_remetente)

        if amigos_ids:
            # Buscar os usuários e seus respectivos perfis de uma só vez (otimizando o banco)
            amigos = Usuario.query.filter(Usuario.id.in_(amigos_ids)).all()

            for amigo in amigos:
                if amigo.perfil and amigo.perfil.data_nascimento:
                    dt_nasc = amigo.perfil.data_nascimento

                    # Gerar a data do aniversário para o ano atual
                    try:
                        nasc_este_ano = dt_nasc.replace(year=hoje.year)
                    except ValueError:
                        # Trata o dia 29 de Fevereiro em anos não-bissextos
                        nasc_este_ano = dt_nasc.replace(year=hoje.year, day=28)

                    # Se o aniversário já passou este ano mas a janela de 7 dias pega a virada de ano,
                    # calculamos também para o próximo ano para não quebrar em dezembrinos/janeirinos
                    if nasc_este_ano < hoje and fim_semana.year > hoje.year:
                        try:
                            nasc_este_ano = dt_nasc.replace(year=fim_semana.year)
                        except ValueError:
                            nasc_este_ano = dt_nasc.replace(year=fim_semana.year, day=28)

                    # 4. Organizar as listas baseado no dia
                    if nasc_este_ano == hoje:
                        aniversariantes_dia.append(amigo)
                    elif hoje < nasc_este_ano <= fim_semana:
                        aniversariantes_semana.append(amigo)

    # 🔥 INJEÇÃO NECESSÁRIA: Busca todas as épocas ordenadas pela cronologia
    epocas_todas = Epoca.query.order_by(Epoca.ordem_cronologica.asc()).all()

    ids_locais_proprietario = obter_ids_locais_proprietario(current_user)

    # 3. RETORNO DA ROTA
    return render_template("perfil_publico.html",
                           user_alvo=user_alvo,
                           status_conexao=status_conexao,
                           sou_remetente=sou_remetente,
                           e_o_proprio=e_o_proprio,
                           postagens=postagens_permitidas,
                           exibir_como_flyer=True,
                           total_postagens=total_mural_bruto,
                           fotos_com_voce=fotos_com_alvo,
                           memorias=memorias_alvo,
                           epocas_todas=epocas_todas,
                           conexao=conexao_atual,
                           conexoes_confirmadas=conexoes_confirmadas,
                           tags_comum_ids=[t.id for t in tags_em_comum],
                           tags_nao_seguidas=tags_nao_seguidas,
                           meus_interesses_ids=set(tags_do_visitante),
                           locais_comum_ids=locais_comum_ids,
                           locais_seguidos=locais_seguidos,
                           signo_nome=s_nome,
                           signo_icone=s_icone,
                           form_convite=form_convite,
                           aniversariantes_dia=aniversariantes_dia,
                           ids_locais_proprietario=ids_locais_proprietario,
                           aniversariantes_semana=aniversariantes_semana)



@current_app.route('/local_v2/<int:local_id>')
@login_required
def perfil_local_v2(local_id):
    from flask import redirect, url_for
    return redirect(url_for('perfil_local', local_id=local_id))


@current_app.route('/locais')
@login_required
def lista_locais():
    termo_busca = request.args.get('busca', '').strip()

    # Usamos o outerjoin para que locais com 0 memórias também apareçam na lista e na busca
    query = database.session.query(
        Local,
        func.count(Postagem.id).filter(Postagem.ativo == True).label('total_memorias')
    ).outerjoin(Postagem, Local.id == Postagem.id_local)

    # Aplica o filtro se o usuário digitou algo na barra de pesquisa
    if termo_busca:
        query = query.filter(
            database.or_(
                Local.nome.ilike(f"%{termo_busca}%"),
                Local.logradouro.ilike(f"%{termo_busca}%"),
                Local.bairro.ilike(f"%{termo_busca}%")
            )
        )

    # Agrupa pelo ID do local para garantir a integridade matemática da contagem
    locais = query.group_by(Local.id).order_by(Local.nome).all()

    return render_template('locais/lista_locais.html',
                           locais=locais,
                           termo_busca=termo_busca)


@current_app.route("/admin/gerar-convite-pioneiro")
@login_required
@apenas_admin
def admin_gerar_convite_pioneiro():
    # Cria o token de uso único vinculado ao Admin atual
    novo_convite = ConviteAdmin(id_admin=current_user.id)
    database.session.add(novo_convite)
    database.session.commit()

    # Gera a URL absoluta para o registro com o token
    link_registro = url_for('registrar', token_pioneiro=novo_convite.token, _external=True)

    texto = quote(f"Olá! Você foi convidado para ser um Pioneiro no FeedIn. "
                  f"Use este link exclusivo (válido para um cadastro): {link_registro}")

    # Redireciona para o WhatsApp (Sem número definido, para você escolher o contato lá)
    return redirect(f"https://api.whatsapp.com/send?text={texto}")

# Rotas de privacidade e segurança

def encriptar_cpf(cpf_limpo):
    # Transforma o CPF (string) em bytes e encripta
    return fernet.encrypt(cpf_limpo.encode())

def descriptografar_cpf(cpf_banco):
    # Desfaz a criptografia para leitura oficial
    return fernet.decrypt(cpf_banco).decode()


from urllib.parse import urlparse, urljoin
from flask import request, current_app, flash, redirect, url_for
from flask_login import login_required, current_user


def _url_retorno_segura(destino_padrao):
    ref = request.referrer
    if not ref:
        return destino_padrao

    host_url = urlparse(request.host_url)
    alvo = urlparse(urljoin(request.host_url, ref))
    if alvo.scheme in ('http', 'https') and alvo.netloc == host_url.netloc:
        return ref
    return destino_padrao


@current_app.route('/admin/reenviar-confirmacao/<int:usuario_id>')
@login_required
def admin_reenviar_confirmacao(usuario_id):
    destino = _url_retorno_segura(url_for('dashboard'))

    if getattr(current_user, 'nivel_acesso', 0) < 9999:
        flash('Acesso negado.', 'danger')
        return redirect(destino)

    usuario = Usuario.query.get_or_404(usuario_id)

    if usuario.active:
        flash(f'O usuário {usuario.username} já está ativo no sistema.', 'info')
        return redirect(destino)

    try:
        token = generate_confirmation_token(usuario.email)
        confirm_url = url_for('confirmar_email', token=token, _external=True)

        msg = Message(
            'Confirme seu e-mail no FeedIn!',
            sender=current_app.config.get('MAIL_USERNAME'),
            recipients=[usuario.email]
        )
        msg.body = f'Olá {usuario.username}! Clique no link para ativar sua conta: {confirm_url}'
        enviar_email_background(msg)

        flash(f'Novo link de confirmação enviado com sucesso para {usuario.email}!', 'success')
    except Exception as e:
        print(f"ERRO REENVIO E-MAIL ADMIN: {e}")
        flash(f'Erro ao agendar o e-mail: {str(e)}', 'danger')

    return redirect(destino)


# TODO (Carlos): MIGRAR PARA AUTH MODULE NA SEMANA QUE VEM
# Esta função está duplicada por razões de prazo.
# Não alterar sem consultar o cronograma de refatoração.


@current_app.route('/processar_identidade', methods=['POST'])
@login_required
def processar_identidade():
    # Para evitar UnboundLocalError com modelos em importações circulares
    from feedin.models import IdentidadeCivil, Perfil

    # 1. Captura e Limpeza Rigorosa
    nome_real = request.form.get('nome_real', '').strip().upper()
    cpf_digitado = re.sub(r'\D', '', request.form.get('cpf', ''))
    data_nasc_str = request.form.get('data_nascimento')
    genero_id = request.form.get("genero")

    # Validação rigorosa de campos vazios
    if not nome_real or not cpf_digitado or not data_nasc_str or not genero_id:
        flash("Todos os campos de identidade são obrigatórios para a validação.", "warning")
        return redirect(url_for('get_perfil', id_usuario=current_user.id, aba='perfil'))

    # 2. Validação Matemática (Estrutural)
    if not validar_cpf_estrutura(cpf_digitado):
        flash("O CPF informado não é válido. Confira os números.", "danger")
        return redirect(url_for('get_perfil', id_usuario=current_user.id, aba='perfil'))

    # 3. Busca pelo Hash (Regra de 1 conta por CPF)
    hash_digitado = IdentidadeCivil.gerar_hash(cpf_digitado)
    cpf_ja_existe = IdentidadeCivil.query.filter_by(cpf_hash=hash_digitado).first()

    if cpf_ja_existe:
        if cpf_ja_existe.usuario_id != current_user.id:
            flash("Este CPF já está vinculado a outra conta no FeedIn.", "danger")
            return redirect(url_for('get_perfil', id_usuario=current_user.id, aba='perfil'))
        else:
            flash("Sua identidade já consta em nossa base.", "info")
            return redirect(url_for('get_perfil', id_usuario=current_user.id, aba='perfil'))

    # 4. Encriptação e Gravação
    try:
        # Conversão segura da string de data para objeto date do Python
        data_nasc_obj = datetime.strptime(data_nasc_str, '%Y-%m-%d').date()

        # Encriptação usando a chave da aplicação (Fernet)
        cpf_protegido = current_app.fernet.encrypt(cpf_digitado.encode())

        nova_identidade = IdentidadeCivil(
            usuario_id=current_user.id,
            nome_completo_oficial=nome_real,
            cpf_criptografado=cpf_protegido,
            cpf_hash=hash_digitado,
            data_nascimento=data_nasc_obj,
            ip_origem=request.remote_addr,
            versao_termos_aceita="1.0-BETA"
        )
        database.session.add(nova_identidade)

        # 5. SINCRONIZAÇÃO DA ALFÂNDEGA COM O PERFIL
        perfil_existente = Perfil.query.filter_by(id_usuario=current_user.id).first()

        if not perfil_existente:
            # Cria o perfil mapeando as variáveis corretas da função
            novo_perfil = Perfil(
                id_usuario=current_user.id,
                nome_completo=nome_real,
                data_nascimento=data_nasc_obj,
                genero=int(genero_id),
                cidade_natal="",
                biografia=""
            )
            database.session.add(novo_perfil)
        else:
            # Se o perfil fantasma já existia na memória/banco, atualizamos com os dados oficiais
            perfil_existente.nome_completo = nome_real
            perfil_existente.data_nascimento = data_nasc_obj
            perfil_existente.genero = int(genero_id)

        # Define o flag que desarma o modal da LGPD no HTML/Front
        current_user.aceite_lgpd = True

        # Um único commit consolida a Identidade, o Perfil e o status do Usuário
        database.session.commit()

        flash("Identidade verificada com sucesso! Prossiga para definir sua foto de perfil.", "success")

        # Mantém no fluxo de onboarding se o nível for menor que 10
        if current_user.nivel_acesso < 10:
            return redirect(url_for('get_perfil', id_usuario=current_user.id))

        return redirect(url_for('dashboard', aba='perfil'))

    except Exception as e:
        database.session.rollback()
        print(f"Erro Crítico na Alfândega: {e}")
        flash("Houve um problema técnico ao salvar seus dados. Tente novamente.", "danger")
        return redirect(url_for('get_perfil', id_usuario=current_user.id, aba='perfil'))

# As rotas abaixo tratam o processo de publicação de conteúdos

# Rotaresponsável por receber o texto, a foto, o ID do local (se houver) e as tags selecionadas.


@current_app.route('/criar-postagem', methods=['POST'])
@login_required
def criar_postagem():
    import os
    import time
    from zoneinfo import ZoneInfo
    from PIL import Image, ImageOps
    from feedin.models import Postagem, Local, AtividadeLocal, Taxonomia, MarcacaoPostagem, UsuarioLocalEpoca
    from feedin.modules.auth.models import ModCadastroCliente
    from feedin.modules.empresa.models import ColaboradorContrato

    fuso_brasil = ZoneInfo("America/Sao_Paulo")
    url_retorno = request.referrer or '/'

    # 1. Coleta Universal de Dados
    id_local = request.form.get('id_local')
    conteudo = request.form.get('conteudo', '').strip()
    url_video = (request.form.get('url_video') or '').strip()
    tipo_postagem = request.form.get('tipo_postagem', 'comum')  # Ex: 'vinculo', 'obito', 'evento', 'nascimento'

    # Campos de Metadados (Memória Social)
    raw_epoca = request.form.get('id_epoca') or request.form.get('periodo_estimado')
    epoca = raw_epoca.strip() if raw_epoca else ''
    relato_extra = request.form.get('descricao', '').strip()  # O "O que mais curte"

    arquivo = request.files.get('imagem')
    tem_arquivo = bool(arquivo and arquivo.filename)
    local = Local.query.get(id_local) if id_local and id_local.isdigit() else None

    # Permissão do recurso de YouTube:
    # - Admin da plataforma: nivel_acesso == 9999
    # - Proprietário da empresa: contrato com papel_nome == 'proprietário' para a empresa marcada
    eh_admin_plataforma = getattr(current_user, 'nivel_acesso', None) == 9999

    eh_proprietario_empresa = False
    if local:
        empresa_id_alvo = getattr(local, 'empresa_id', None) or local.id
        clientes_ids = [
            c.id for c in ModCadastroCliente.query.filter_by(usuario_id=current_user.id).all()
        ]
        filtros_vinculo = [ColaboradorContrato.id_usuario == current_user.id]
        if clientes_ids:
            filtros_vinculo.append(ColaboradorContrato.id_cadastro_cliente.in_(clientes_ids))

        contratos = ColaboradorContrato.query.filter(
            ColaboradorContrato.id_local == empresa_id_alvo,
            or_(*filtros_vinculo)
        ).all()

        eh_proprietario_empresa = any(
            (contrato.papel_nome or '').strip().lower() in ('proprietario', 'proprietário')
            and (not contrato.status_profissional or contrato.status_profissional.strip().lower() in ('ativo', 'ativa'))
            for contrato in contratos
        )

    pode_usar_youtube = bool(eh_admin_plataforma or eh_proprietario_empresa)

    # Tratamento de ID numérico para Época (se enviado ID)
    id_epoca_num = int(epoca) if epoca and epoca.isdigit() else None

    # 2. Lógica de Construção de Narrativa (O "Cérebro" da Rota)
    if tipo_postagem == 'vinculo':
        texto_gerado = "Resgatou uma memória"
        if epoca:
            texto_gerado += f" da época de {epoca}"
        if relato_extra:
            texto_gerado += f": {relato_extra}"

        conteudo = f"{texto_gerado}. {conteudo}" if conteudo else texto_gerado

    # Só incorpora url_video quando o usuário tem permissão para usar o recurso do YouTube
    if url_video and pode_usar_youtube and url_video not in conteudo:
        conteudo = f"{conteudo}\n{url_video}".strip() if conteudo else url_video

    # Verifica se há link de vídeo externo do YouTube
    helper_video = globals().get('extrair_embed_video') or getattr(current_app.jinja_env.globals, 'get', lambda *_: None)('extrair_embed_video')
    embed_video = helper_video(conteudo) if (pode_usar_youtube and callable(helper_video)) else None
    tem_video = bool(embed_video and embed_video.get('plataforma') == 'youtube')

    # 3. Validação de Regras de Negócio
    if not conteudo and not tem_arquivo:
        flash("Sua memória precisa de um texto ou uma foto!", "warning")
        return redirect(url_retorno)

    imagem_obrigatoria = True
    if (local and not local.esta_ativo) or tipo_postagem in ['vinculo', 'obito']:
        imagem_obrigatoria = False

    # Exige fotografia apenas quando não houver vídeo válido do YouTube nem exceção do tipo/local
    if imagem_obrigatoria and not tem_arquivo and not tem_video:
        msg_sem_midia = (
            "Para este registro, envie uma foto ou informe um link válido do YouTube."
            if pode_usar_youtube
            else "Para este registro, envie uma foto."
        )
        flash(msg_sem_midia, "warning")
        return redirect(url_retorno)

    # 4. Processamento de Imagem (Isolado na raiz static/uploads/posts)
    nome_final = None
    if tem_arquivo:
        try:
            diretorio_posts = os.path.join(current_app.root_path, 'static', 'uploads', 'posts')
            os.makedirs(diretorio_posts, exist_ok=True)

            img = Image.open(arquivo)
            img = ImageOps.exif_transpose(img)

            if img.mode in ('RGBA', 'LA') or (img.mode == 'P' and 'transparency' in img.info):
                img = img.convert('RGBA')
            elif img.mode != 'RGB':
                img = img.convert('RGB')

            # Redimensiona mantendo proporção para o Feed
            img.thumbnail((1200, 1200), Image.Resampling.LANCZOS)

            # Mantém o padrão de nomenclatura existente no banco (post_ID_TIMESTAMP.webp)
            timestamp = int(time.time())
            nome_final = f"post_{current_user.id}_{timestamp}.webp"
            caminho_completo = os.path.join(diretorio_posts, nome_final)

            img.save(caminho_completo, 'WEBP', quality=85, optimize=True)

        except Exception as e:
            print(f"Erro no processamento da imagem do post: {e}")
            flash("Formato de imagem inválido ou erro técnico ao processar a foto.", "danger")
            return redirect(url_retorno)

    # 5. Persistência no Banco de Dados
    try:
        # 1. Instância da Postagem (O que vai para o Feed)
        nova_postagem = Postagem(
            id_usuario=current_user.id,
            id_local=local.id if local else None,
            id_epoca=id_epoca_num,
            conteudo=conteudo,
            imagem_url=nome_final,
            data_criacao=datetime.now(fuso_brasil),
            ativo=True
        )

        # Prepara o ID da postagem na sessão antes de criar os vínculos e marcações
        database.session.add(nova_postagem)
        database.session.flush()

        # =======================================================================
        # 🧠 ENGENHARIA DO GRAFO: REGISTRO DE VÍNCULO ESPAÇO-TEMPORAL
        # =======================================================================
        if local and id_epoca_num:
            vinculo_grafo = UsuarioLocalEpoca.query.filter_by(
                id_usuario=current_user.id,
                id_local=local.id,
                id_epoca=id_epoca_num
            ).first()

            if not vinculo_grafo:
                novo_no_grafo = UsuarioLocalEpoca(
                    id_usuario=current_user.id,
                    id_local=local.id,
                    id_epoca=id_epoca_num
                )
                database.session.add(novo_no_grafo)
                print(f"🌱 [Grafo] Novo nó registrado: Usuário {current_user.id} no Local {local.id} na Época {id_epoca_num}")

        # =======================================================================
        # REGRA DE CONTORNO: VÍNCULO AUTOMÁTICO COM O LOCAL (SEGUIR)
        # =======================================================================
        if local:
            segue_local = AtividadeLocal.query.filter_by(
                id_criador=current_user.id,
                id_local=local.id
            ).first()

            if not segue_local:
                vinculo_automatico = AtividadeLocal(
                    nome="Memória de Vínculo" if tipo_postagem == 'vinculo' else "Seguidor Silencioso",
                    id_criador=current_user.id,
                    id_local=local.id,
                    periodo_estimado=epoca if tipo_postagem == 'vinculo' else None,
                    descricao=relato_extra if tipo_postagem == 'vinculo' else "Seguiu ao publicar uma memória",
                    data_criacao=datetime.now(fuso_brasil)
                )
                database.session.add(vinculo_automatico)

            elif tipo_postagem == 'vinculo':
                segue_local.nome = "Memória de Vínculo"
                segue_local.periodo_estimado = epoca
                segue_local.descricao = relato_extra

        # =======================================================================
        # REGRA DE CONTORNO: VÍNCULO AUTOMÁTICO COM AS TAGS (INTERESSES)
        # =======================================================================
        tags_ids = request.form.get('tags_ids', '')
        if tags_ids:
            ids_t = [int(i) for i in tags_ids.split(',') if i.strip().isdigit()]
            tags_objetos = Taxonomia.query.filter(Taxonomia.id.in_(ids_t)).all()

            nova_postagem.tags_afinidade.extend(tags_objetos)

            for tag in tags_objetos:
                if tag not in current_user.interesses:
                    current_user.interesses.append(tag)

        # =======================================================================
        # SEGURANÇA MÁXIMA: MARCAÇÃO DE USUÁRIOS (CONEXÕES ACEITAS NOS 2 SENTIDOS)
        # =======================================================================
        pessoas_ids = (request.form.get('pessoas_ids') or '').strip()
        if pessoas_ids:
            ids_p = [int(i) for i in pessoas_ids.split(',') if i.strip().isdigit()]

            conectados_ids = {amigo.id for amigo in (getattr(current_user, 'amigos', None) or [])}

            conexoes_aceitas = Conexoes.query.filter(
                func.lower(Conexoes.status) == 'aceito',
                or_(
                    Conexoes.id_remetente == current_user.id,
                    Conexoes.id_destinatario == current_user.id,
                )
            ).all()

            for conn in conexoes_aceitas:
                if conn.id_remetente == current_user.id and conn.id_destinatario:
                    conectados_ids.add(conn.id_destinatario)
                elif conn.id_destinatario == current_user.id and conn.id_remetente:
                    conectados_ids.add(conn.id_remetente)

            for id_marcado in ids_p:
                if id_marcado == current_user.id:
                    continue

                if id_marcado in conectados_ids:
                    nova_marcacao = MarcacaoPostagem(
                        postagem_id=nova_postagem.id,
                        usuario_id=id_marcado,
                        solicitante_id=current_user.id,
                        status='aceito',
                        criado_em=datetime.now(fuso_brasil)
                    )
                    database.session.add(nova_marcacao)
                else:
                    print(
                        f"[ALERTA DE SEGURANÇA] Usuário {current_user.id} tentou marcar ID {id_marcado} sem conexão aceita.")

        # Commit final da transação completa
        database.session.commit()
        flash("Memória compartilhada com sucesso!", "success")

    except Exception as e:
        database.session.rollback()
        print(f"--- ERRO CRÍTICO NA POSTAGEM: {e} ---")
        import traceback
        traceback.print_exc()
        flash("Houve um erro técnico ao salvar.", "danger")

    return redirect(url_retorno)


@current_app.before_request
def bloquear_usuarios_incompletos():
    if current_user and current_user.is_authenticated:
        # 1. BIFURCAÇÃO MÓDULO: Clientes Auth seguem o fluxo sem as regras do Core
        if isinstance(current_user, ModCadastroCliente):
            return

        # 2. BIFURCAÇÃO CORE: Mantém intacta a sua lógica e lista de rotas originais
        rotas_permitidas = [
            'get_perfil',
            'processar_identidade',
            'editar_perfil',
            'upload_foto_perfil',
            'servir_foto_perfil',
            'realizar_logout',
            'logout',
            'adicionar_apelido',
            'editar_apelido',
            'excluir_apelido',
            'favicon',    # <-- ADICIONADO (Culpado 1)
            'serve_sw',   # <-- ADICIONADO (Culpado 2)
            'static'
        ]

        if current_user.nivel_acesso < 10 and request.endpoint not in rotas_permitidas:
            print(f"DEBUG ALFÂNDEGA: Rota bloqueada detectada -> '{request.endpoint}'")
            flash("Por favor, conclua a validação do seu perfil para acessar os recursos da plataforma.", "warning")
            return redirect(url_for('get_perfil', id_usuario=current_user.id))


@current_app.route("/editar_post/<int:post_id>", methods=['POST'])
@login_required
def editar_post(post_id):
    from feedin.models import Postagem, UsuarioLocalEpoca
    post = Postagem.query.get_or_404(post_id)
    url_retorno = request.referrer or '/'

    # 1. Defesa de Perímetro (Segurança)
    if post.id_usuario != current_user.id and current_user.nivel_acesso < 9999:
        flash("Ação não permitida.", "danger")
        return redirect(url_retorno)

    # 🚨 TRAVA DO REPOST: Impede modificação de memórias propagadas
    if post.id_repost_original is not None:
        flash("Não é possível editar uma memória repostada.", "warning")
        return redirect(url_retorno)

    # 2. Captura dos Dados do Formulário (Texto, Vídeo, Época e Local)
    novo_conteudo = request.form.get('conteudo', '').strip()
    url_video = (request.form.get('url_video') or '').strip()
    raw_epoca = request.form.get('id_epoca')
    raw_local = request.form.get('id_local')

    if url_video and url_video not in novo_conteudo:
        novo_conteudo = f"{novo_conteudo}\n{url_video}".strip() if novo_conteudo else url_video

    if not novo_conteudo:
        flash("O conteúdo da história não pode ficar vazio.", "warning")
        return redirect(url_retorno)

    # Garante que um post sem foto original não perca seu único elemento visual (vídeo válido)
    helper_video = globals().get('extrair_embed_video') or getattr(
        current_app.jinja_env.globals, 'get', lambda *_: None
    )('extrair_embed_video')
    embed_novo = helper_video(novo_conteudo) if callable(helper_video) else None

    if not post.imagem_url and not embed_novo:
        flash(
            "Como esta publicação não possui fotografia, mantenha ou informe um link válido de vídeo (YouTube ou TikTok).",
            "warning"
        )
        return redirect(url_retorno)

    try:
        # Guardamos o rastro antigo antes de alterar o objeto
        id_local_antigo = post.id_local
        id_epoca_antiga = post.id_epoca

        # Atualização do conteúdo
        post.conteudo = novo_conteudo

        # Tratamento seguro de casting para inteiro
        nova_id_epoca = int(raw_epoca) if raw_epoca and raw_epoca.isdigit() else None
        novo_id_local = int(raw_local) if raw_local and raw_local.isdigit() and raw_local != '0' else None

        if nova_id_epoca:
            post.id_epoca = nova_id_epoca

        # =================================================================
        # 🧠 ENGENHARIA DO GRAFO: REMAPEAMENTO SE MUDAR LOCAL OU ÉPOCA
        # =================================================================
        mudou_local = novo_id_local != id_local_antigo
        mudou_epoca = nova_id_epoca and (nova_id_epoca != id_epoca_antiga)

        if mudou_local or mudou_epoca:
            post.id_local = novo_id_local
            print(
                f"🔄 [Remapeamento] Post {post_id} alterado. Local: {id_local_antigo} -> {novo_id_local} | Época: {id_epoca_antiga} -> {nova_id_epoca}"
            )

            # --- LIMPEZA: O usuário tinha um vínculo com o (LOCAL ANTIGO + ÉPOCA ANTIGA)? ---
            if id_local_antigo and id_epoca_antiga:
                restou_postagem = Postagem.query.filter_by(
                    id_usuario=current_user.id,
                    id_local=id_local_antigo,
                    id_epoca=id_epoca_antiga,
                    ativo=True
                ).filter(Postagem.id != post.id).first()

                if not restou_postagem:
                    no_antigo = UsuarioLocalEpoca.query.filter_by(
                        id_usuario=current_user.id,
                        id_local=id_local_antigo,
                        id_epoca=id_epoca_antiga
                    ).first()
                    if no_antigo:
                        database.session.delete(no_antigo)
                        print(
                            f"🧹 [Grafo] Nó antigo desfeito: Usuário deixou de frequentar o Local {id_local_antigo} na Época {id_epoca_antiga}"
                        )

            # --- INCREMENTO: Criar o novo vínculo no Grafo para a nova combinação ---
            if post.id_local and post.id_epoca:
                vinculo_existente = UsuarioLocalEpoca.query.filter_by(
                    id_usuario=current_user.id,
                    id_local=post.id_local,
                    id_epoca=post.id_epoca
                ).first()

                if not vinculo_existente:
                    novo_no = UsuarioLocalEpoca(
                        id_usuario=current_user.id,
                        id_local=post.id_local,
                        id_epoca=post.id_epoca
                    )
                    database.session.add(novo_no)
                    print(
                        f"🌱 [Grafo] Novo nó adicionado: Usuário agora frequenta o Local {post.id_local} na Época {post.id_epoca}"
                    )

        # =================================================================
        # PROCESSAMENTO DE IMAGEM (MANTIDO APENAS SE ENVIADO NO FORMULÁRIO)
        # =================================================================
        file = request.files.get('imagem_post')
        if file and file.filename != '' and 'salvar_imagem_modulo' in globals():
            novo_nome_imagem = salvar_imagem_modulo(file, current_user.id, modulo='posts')
            if novo_nome_imagem:
                post.imagem_url = novo_nome_imagem

        database.session.commit()
        flash("História e vínculos espaciais atualizados com sucesso! 🗺️🎉", "success")

    except Exception as e:
        database.session.rollback()
        print(f"❌ ERRO CRÍTICO AO REMAPEAR POSTAGEM: {e}")
        import traceback
        traceback.print_exc()
        flash("Erro técnico ao processar a alteração da postagem.", "danger")

    return redirect(url_retorno)


def _coletar_ids_cadeia_repost(post_alvo, post_orig, autor_repost_id):
    """Retorna IDs preservando ordem e sem duplicar quem já está na cadeia."""
    ids_ordenados = []
    vistos = set()

    def _adicionar(uid):
        if uid and uid != autor_repost_id and uid not in vistos:
            vistos.add(uid)
            ids_ordenados.append(uid)

    # 1. Autor da publicação original
    _adicionar(post_orig.id_usuario)

    # 2. Pessoas já marcadas/confirmadas na origem e no alvo (se for repost intermediário)
    fontes = [post_orig] if post_alvo.id == post_orig.id else [post_orig, post_alvo]
    for fonte in fontes:
        for marc in (fonte.todas_as_marcacoes or []):
            if getattr(marc, 'status', None) == 'aceito':
                pid = (
                    marc.solicitante_id
                    if getattr(marc, 'solicitante_id', None) and marc.solicitante_id != fonte.id_usuario
                    else getattr(marc, 'usuario_id', None)
                )
                _adicionar(pid)

    # 3. Autor intermediário caso o alvo já seja um repost
    if post_alvo.id != post_orig.id:
        _adicionar(post_alvo.id_usuario)

    return ids_ordenados


@current_app.route('/postagem/<int:id_post>/repost', methods=['POST'])
@login_required
def repostar_memoria(id_post):
    post_alvo = Postagem.query.get_or_404(id_post)
    post_orig = Postagem.query.get(post_alvo.id_repost_original) if post_alvo.id_repost_original is not None else post_alvo
    if not post_orig:
        post_orig = post_alvo

    if post_orig.id_usuario == current_user.id:
        flash('Você não pode repostar sua própria história!', 'warning')
        return redirect(request.referrer or url_for('dashboard'))

    novo_repost = Postagem(
        conteudo=f"Repostando @{post_orig.autor.username}",
        id_usuario=current_user.id,
        id_repost_original=post_orig.id,
        id_local=post_orig.id_local,
        id_epoca=post_orig.id_epoca,
        data_criacao=datetime.now(timezone.utc)
    )
    database.session.add(novo_repost)
    database.session.flush()  # Garante novo_repost.id antes de gravar marcações

    ids_presentes = _coletar_ids_cadeia_repost(post_alvo, post_orig, current_user.id)
    for uid in ids_presentes:
        database.session.add(MarcacaoPostagem(
            postagem_id=novo_repost.id,
            usuario_id=uid,
            solicitante_id=current_user.id,
            status='aceito'
        ))

    database.session.commit()
    flash('Memória propagada com sucesso no seu mural!', 'success')
    return redirect(request.referrer or url_for('dashboard'))


@current_app.route('/excluir_post/<int:post_id>', methods=['POST'])
@login_required
def excluir_post(post_id):
    from feedin.models import Postagem, UsuarioLocalEpoca
    post = Postagem.query.get_or_404(post_id)

    # Validação de segurança estrita
    if post.id_usuario != current_user.id and current_user.nivel_acesso < 9999:
        flash("Você não tem permissão para excluir esta postagem.", "danger")
        return redirect(request.referrer)

    try:
        # 1. Se você usa exclusão física, delete os arquivos do disco
        if post.imagem_url and post.imagem_url != 'default.jpg':
            import os
            from flask import current_app
            caminho_imagem = os.path.join(current_app.root_path, 'static', 'uploads', 'posts', post.imagem_url)
            if os.path.exists(caminho_imagem):
                try:
                    os.remove(caminho_imagem)
                except Exception as e_file:
                    print(f"⚠️ Erro ao remover arquivo de post deletado: {e_file}")

        # 2. EXCLUSÃO LÓGICA (Recomendada): Protege contra quebras por conta de comentários/likes
        if hasattr(post, 'ativo'):
            post.ativo = False
        else:
            # Caso queira manter a exclusão física rígida, você precisará apagar os comentários relacionados antes
            # Exemplo se necessário: Comentario.query.filter_by(id_post=post.id).delete()
            database.session.delete(post)

        # 3. MANUTENÇÃO DO GRAFO (Remove o nó se o usuário não tiver mais posts ali)
        if post.id_local and post.id_epoca:
            restou_outra_historia = Postagem.query.filter_by(
                id_usuario=current_user.id,
                id_local=post.id_local,
                id_epoca=post.id_epoca
            ).filter(Postagem.id != post.id).first() # Adicionar 'Postagem.ativo == True' se usar lógica

            if not restou_outra_historia:
                vinculo_no = UsuarioLocalEpoca.query.filter_by(
                    id_usuario=current_user.id,
                    id_local=post.id_local,
                    id_epoca=post.id_epoca
                ).first()
                if vinculo_no:
                    database.session.delete(vinculo_no)

        database.session.commit()
        flash("Memória removida com sucesso de nossa linha do tempo.", "success")

    except Exception as e:
        database.session.rollback()
        print(f"❌ ERRO AO EXCLUIR POSTAGEM {post_id}: {e}")
        flash(f"Erro técnico ao excluir registro: {str(e)}", "danger")

    return redirect(request.referrer)


@current_app.route('/comentar_post/<int:post_id>', methods=['POST'])
@login_required
def comentar_post(post_id):
    post_alvo = Postagem.query.get_or_404(post_id)
    texto = (request.form.get('texto') or '').strip()
    raw_pai_id = request.form.get('id_comentario_pai')

    if not texto:
        return jsonify({"status": "error", "message": "O comentário não pode estar vazio."}), 400

    # Redireciona repost para a postagem raiz original
    post = Postagem.query.get(post_alvo.id_repost_original) if post_alvo.id_repost_original is not None else post_alvo
    if not post:
        post = post_alvo
    id_final_postagem = post.id

    id_comentario_pai = None
    comentario_pai_obj = None
    if raw_pai_id and str(raw_pai_id).isdigit():
        pai_candidato = PostagemComentario.query.get(int(raw_pai_id))
        if pai_candidato and pai_candidato.id_postagem == id_final_postagem and pai_candidato.ativo:
            id_comentario_pai = pai_candidato.id
            comentario_pai_obj = pai_candidato

    try:
        novo_comentario = PostagemComentario(
            id_postagem=id_final_postagem,
            id_usuario=current_user.id,
            id_comentario_pai=id_comentario_pai,
            texto=texto,
            data_comentario=datetime.now(timezone.utc),
            ativo=True
        )
        database.session.add(novo_comentario)

        usuarios_notificados = set()

        # Se for resposta a outro comentário, prioriza notificar o autor desse comentário
        if comentario_pai_obj and comentario_pai_obj.id_usuario != current_user.id:
            database.session.add(Notificacao(
                id_usuario_destino=comentario_pai_obj.id_usuario,
                id_usuario_origem=current_user.id,
                id_postagem_referencia=post.id,
                mensagem="respondeu ao seu comentário.",
                tipo="comentario"
            ))
            usuarios_notificados.add(comentario_pai_obj.id_usuario)

        if post.id_usuario != current_user.id and post.id_usuario not in usuarios_notificados:
            database.session.add(Notificacao(
                id_usuario_destino=post.id_usuario,
                id_usuario_origem=current_user.id,
                id_postagem_referencia=post.id,
                mensagem="comentou em sua publicação.",
                tipo="comentario"
            ))
            usuarios_notificados.add(post.id_usuario)

        for pessoa in post.pessoas_marcadas_confirmadas:
            if pessoa.id != current_user.id and pessoa.id not in usuarios_notificados:
                database.session.add(Notificacao(
                    id_usuario_destino=pessoa.id,
                    id_usuario_origem=current_user.id,
                    id_postagem_referencia=post.id,
                    mensagem="comentou em uma lembrança onde você está identificado.",
                    tipo="comentario"
                ))
                usuarios_notificados.add(pessoa.id)

        if post.tags:
            tag_ids = [t.id for t in post.tags]
            usuarios_interessados_ids = [res[0] for res in database.session.query(
                usuarios_interesses.c.usuario_id
            ).filter(
                usuarios_interesses.c.taxonomia_id.in_(tag_ids)
            ).distinct().all()]

            for user_id in usuarios_interessados_ids:
                if user_id != current_user.id and user_id not in usuarios_notificados:
                    database.session.add(Notificacao(
                        id_usuario_destino=user_id,
                        id_usuario_origem=current_user.id,
                        id_postagem_referencia=post.id,
                        mensagem="comentou em uma publicação sobre um tema que você segue.",
                        tipo="comentario"
                    ))
                    usuarios_notificados.add(user_id)

        database.session.commit()
        return jsonify({"status": "success", "message": "Comentário enviado!"})

    except Exception as e:
        database.session.rollback()
        print(f"ERRO CRÍTICO AO COMENTAR: {str(e)}")
        return jsonify({"status": "error", "message": "Erro ao comentário."}), 500


@current_app.route('/reagir_post/<int:post_id>/<string:tipo>', methods=['POST'])
@login_required
def reagir_post(post_id, tipo):
    post = Postagem.query.get_or_404(post_id)
    msg = "Operação iniciada"  # Valor inicial para evitar erro de referência

    reacao_existente = PostagemInteracao.query.filter_by(
        id_postagem=post_id,
        id_usuario=current_user.id
    ).first()

    try:
        if reacao_existente:
            if reacao_existente.tipo == tipo:
                # Toggle: Se clicou no mesmo, remove
                database.session.delete(reacao_existente)
                msg = "Reação removida."
            else:
                # Atualiza para o novo tipo (ex: de 'curti' para 'nao_curti')
                reacao_existente.tipo = tipo
                msg = f"Reação alterada para {tipo}."
        else:
            # Nova reação
            nova_reacao = PostagemInteracao(
                id_postagem=post_id,
                id_usuario=current_user.id,
                tipo=tipo
            )
            database.session.add(nova_reacao)
            msg = "Você reagiu à postagem."

            # GATILHO DE NOTIFICAÇÃO (Apenas para novas reações)
            if post.id_usuario != current_user.id:
                nickname_reagiu = current_user.username
                trecho_post = (post.conteudo[:20] + '...') if post.conteudo and len(post.conteudo) > 20 else (
                            post.conteudo or "")

                # ATENÇÃO: Verifique se sua model Notificacao realmente tem o campo 'msg'
                # Removi o campo 'msg' aqui para evitar erro caso ele não exista na Notificacao
                notif = Notificacao(
                    id_usuario_destino=post.id_usuario,
                    id_usuario_origem=current_user.id,
                    id_postagem_referencia=post.id,
                    mensagem=f"@{nickname_reagiu} reagiu à sua memória: '{trecho_post}'",
                    tipo="reacao",
                    data_criacao=datetime.now(timezone.utc)
                )
                database.session.add(notif)

        # O COMMIT DEVE FICAR AQUI (Fora dos IFs, para salvar qualquer mudança)
        database.session.commit()
        # Buscamos os novos totais para enviar ao Front-end
        total_curtidas = PostagemInteracao.query.filter_by(id_postagem=post_id, tipo='curti').count()
        total_nao_curtidas = PostagemInteracao.query.filter_by(id_postagem=post_id, tipo='nao_curti').count()
        return jsonify({
            "status": "success",
            "message": msg,
            "novo_total_curti": total_curtidas,
            "novo_total_nao_curti": total_nao_curtidas
        })

    except Exception as e:
        database.session.rollback()
        print(f"ERRO NO BANCO: {str(e)}")
        return jsonify({"status": "error", "message": str(e)}), 500


@current_app.route('/excluir_comentario/<int:comentario_id>', methods=['POST'])
@login_required
def excluir_comentario(comentario_id):
    comentario = PostagemComentario.query.get_or_404(comentario_id)

    # Segurança: Apenas o dono do comentário ou o dono do POST podem excluir
    post = Postagem.query.get(comentario.id_postagem)
    if comentario.id_usuario != current_user.id and post.id_usuario != current_user.id:
        return jsonify({"status": "error", "message": "Permissão negada."}), 403

    comentario.ativo = False  # Exclusão lógica para preservar integridade
    database.session.commit()
    return jsonify({"status": "success", "message": "Comentário removido."})


# Para que a marcação de pessoas funcione (Apenas conexões aceitas na Teia)
from flask_login import current_user
from flask import jsonify, request


@current_app.route('/buscar_usuarios')
def buscar_usuarios():
    if not current_user.is_authenticated:
        return jsonify([])

    # Importando os seus modelos reais do projeto
    from feedin.models import Usuario, Perfil, Conexoes
    from sqlalchemy import or_

    termo = request.args.get('q', '').strip()
    if len(termo) < 2:
        return jsonify([])

    # 1. Busca todas as conexões ACEITAS onde o usuário atual participa (como remetente OU destinatário)
    vinculos = Conexoes.query.filter(
        or_(Conexoes.id_remetente == current_user.id, Conexoes.id_destinatario == current_user.id),
        Conexoes.status == 'aceito'
    ).all()

    # 2. Extrai os IDs dos amigos de dentro dessas conexões
    ids_amigos = []
    for v in vinculos:
        if v.id_remetente != current_user.id:
            ids_amigos.append(v.id_remetente)
        if v.id_destinatario != current_user.id:
            ids_amigos.append(v.id_destinatario)

    # Se o usuário não tiver nenhuma conexão aceita na Teia, encerra com lista vazia
    if not ids_amigos:
        return jsonify([])

    busca = f"%{termo}%"

    # 3. Faz a busca por Nome ou Username filtrando estritamente dentro dos IDs coletados
    usuarios = Usuario.query.join(Perfil).filter(
        Usuario.id.in_(ids_amigos),
        or_(
            Usuario.username.ilike(busca),
            Perfil.nome_completo.ilike(busca)
        )
    ).limit(10).all()

    # 4. Estrutura o retorno JSON esperado pelo seu JavaScript do modal
    resultados = []
    for u in usuarios:
        nome_real = u.perfil.nome_completo.strip() if (u.perfil and u.perfil.nome_completo) else None
        resultados.append({
            'id': u.id,
            'username': u.username,
            'nome_completo': nome_real if nome_real else "Usuário sem nome"
        })

    return jsonify(resultados)

@current_app.route('/postagem/<int:post_id>/solicitar-marcacao', methods=['POST'])
@login_required
def solicitar_marcacao_olha_eu_ali(post_id):
    from zoneinfo import ZoneInfo
    from feedin.models import Postagem, MarcacaoPostagem

    post = Postagem.query.get_or_404(post_id)

    # Se for repost, direciona a solicitação para a postagem original quando aplicável
    alvo_id = post.id_repost_original or post.id
    post_alvo = Postagem.query.get(alvo_id) or post

    if post_alvo.id_usuario == current_user.id:
        return jsonify({
            'sucesso': False,
            'mensagem': 'Esta memória já é sua.'
        }), 400

    marcacao_existente = MarcacaoPostagem.query.filter_by(
        postagem_id=post_alvo.id,
        usuario_id=current_user.id
    ).first()

    if marcacao_existente:
        if marcacao_existente.status == 'aceito':
            return jsonify({
                'sucesso': True,
                'status': 'aceito',
                'mensagem': 'Você já consta nesta memória.'
            })
        if marcacao_existente.status == 'pendente':
            return jsonify({
                'sucesso': True,
                'status': 'pendente',
                'mensagem': 'Solicitação já enviada e aguardando aprovação.'
            })

        # Se havia sido recusada/removida anteriormente, reabre como pendente
        marcacao_existente.status = 'pendente'
        marcacao_existente.solicitante_id = current_user.id
        marcacao_existente.respondido_em = None
        marcacao_existente.criado_em = datetime.now(ZoneInfo("America/Sao_Paulo")).replace(tzinfo=None)
        database.session.commit()
        return jsonify({
            'sucesso': True,
            'status': 'pendente',
            'mensagem': 'Solicitação enviada!'
        })

    try:
        nova_marcacao = MarcacaoPostagem(
            postagem_id=post_alvo.id,
            usuario_id=current_user.id,
            solicitante_id=current_user.id,
            status='pendente',
            criado_em=datetime.now(ZoneInfo("America/Sao_Paulo")).replace(tzinfo=None)
        )
        database.session.add(nova_marcacao)
        database.session.commit()

        return jsonify({
            'sucesso': True,
            'status': 'pendente',
            'mensagem': 'Solicitação enviada para aprovação!'
        })
    except Exception as e:
        database.session.rollback()
        print(f"Erro ao salvar solicitação 'Olha eu ali': {e}")
        return jsonify({
            'sucesso': False,
            'mensagem': 'Erro técnico ao registrar sua solicitação.'
        }), 500


# consulta que gera a visão que o empreendedor de Piracicaba precisa para tomar decisões:
def relatorio_nicho_piracicaba():
    print("\n📊 RELATÓRIO DE DEMANDA OTIMIZADO - FEEDIN PIRACICABA")
    print("-" * 60)

    try:
        # Subquery para contar seguidores por tag de uma só vez
        sub_seguidores = database.session.query(
            usuarios_interesses.c.taxonomia_id.label('tag_id'),
            func.count(usuarios_interesses.c.usuario_id).label('total_seg')
        ).group_by(usuarios_interesses.c.taxonomia_id).subquery()

        # Subquery para contar memórias por tag de uma só vez
        sub_memorias = database.session.query(
            postagem_tags.c.taxonomia_id.label('tag_id'),
            func.count(postagem_tags.c.postagem_id).label('total_mem')
        ).group_by(postagem_tags.c.taxonomia_id).subquery()

        # Consulta principal: Junta a Taxonomia com os totais calculados
        # Usamos outerjoin para trazer a tag mesmo se um dos contadores for zero
        relatorio = database.session.query(
            Taxonomia.nome,
            func.coalesce(sub_seguidores.c.total_seg, 0).label('seguidores'),
            func.coalesce(sub_memorias.c.total_mem, 0).label('memorias')
        ).outerjoin(sub_seguidores, Taxonomia.id == sub_seguidores.c.tag_id)\
         .outerjoin(sub_memorias, Taxonomia.id == sub_memorias.c.tag_id)\
         .filter((sub_seguidores.c.total_seg > 0) | (sub_memorias.c.total_mem > 0))\
         .order_by(func.coalesce(sub_seguidores.c.total_seg, 0).desc())\
         .all() # <-- UMA ÚNICA CONSULTA AO BANCO!

        # Exibe o resultado já ordenado pelo ranking real de relevância
        for nome, seguidores, memorias in relatorio:
            print(f"Tag: {nome:<20} | Seguidores: {seguidores:<4} | Memórias: {memorias}")

    except Exception as e:
        print(f"❌ Erro ao gerar relatório: {e}")

    print("-" * 60)


def afinidade_entre_tags(tag_a_id, tag_b_id):
    # Encontra usuários que estão em AMBAS as tags
    interseccao = database.session.query(usuarios_interesses.c.usuario_id) \
        .filter(usuarios_interesses.c.taxonomia_id == tag_a_id) \
        .intersect(
        database.session.query(usuarios_interesses.c.usuario_id) \
            .filter(usuarios_interesses.c.taxonomia_id == tag_b_id)
    ).count()

    return interseccao


@current_app.route('/local/avaliar/<int:local_id>', methods=['POST'])
@login_required
def avaliar_local(local_id):
    dados = request.get_json()
    if not dados:
        return jsonify({"sucesso": False, "mensagem": "Dados inválidos."}), 400

    # Captura correta das variáveis vindas do JSON
    nota_enviada = dados.get('nota')
    feedback_enviado = dados.get('feedback')

    # 1. A "Regra de Ouro": Só quem segue, avalia.
    segue = VinculoUsuarioLocal.query.filter_by(
        usuario_id=current_user.id,
        local_id=local_id
    ).first()

    if not segue:
        return jsonify({"sucesso": False, "mensagem": "Você precisa seguir o local para avaliar."}), 403

    # 3. Validação de feedback
    if not feedback_enviado or len(feedback_enviado.strip()) < 5:
        return jsonify({"sucesso": False, "mensagem": "Conte-nos um pouco sobre sua experiência!"}), 400

    try:
        # 4. Busca avaliação existente para Atualizar ou Criar
        avaliacao = AvaliacaoLocal.query.filter_by(
            id_usuario=current_user.id,
            id_local=local_id
        ).first()

        if avaliacao:
            avaliacao.nota = nota_enviada
            avaliacao.feedback = feedback_enviado
            avaliacao.data_avaliacao = datetime.now(timezone.utc)
            msg = "Sua avaliação foi atualizada!"
        else:
            # CORREÇÃO AQUI: Usando as variáveis que existem no escopo
            nova_avaliacao = AvaliacaoLocal(
                id_local=local_id,         # Era id_local, agora é local_id (o que vem no def)
                id_usuario=current_user.id,
                nota=int(nota_enviada),    # Era nota, agora é nota_enviada
                feedback=feedback_enviado  # Era comentario, agora é feedback_enviado
            )
            database.session.add(nova_avaliacao)
            msg = "Sua memória foi registrada com sucesso!"

        database.session.commit()
        return jsonify({"sucesso": True, "mensagem": msg})

    except Exception as e:
        database.session.rollback()
        print(f"Erro ao salvar avaliação: {e}") # Log para você ver no terminal
        return jsonify({"sucesso": False, "mensagem": "Erro técnico ao salvar."}), 500


@current_app.route('/local/reivindicar/<int:local_id>', methods=['POST'])
@login_required
def registrar_reivindicacao(local_id):
    # 1. Verifica se já existe um pedido pendente desse usuário para esse local
    reivindicacao_existente = ReivindicacaoLocal.query.filter_by(
        id_local=local_id,
        id_usuario=current_user.id
    ).first()

    if not reivindicacao_existente:
        # 2. Cria o registro na tabela que desenhamos
        nova_solicitacao = ReivindicacaoLocal(
            id_local=local_id,
            id_usuario=current_user.id,
            status='pendente'
        )
        database.session.add(nova_solicitacao)
        database.session.commit()

        # 3. Feedback visual (Flash message)
        flash(f"Interesse registrado para {Local.query.get(local_id).nome}! Em breve entraremos em contato.", "success")
    else:
        flash("Você já possui uma solicitação de gestão em análise para este local.", "info")

    return redirect(url_for('perfil_local', local_id=local_id))


@current_app.route('/postagem/<int:id_postagem>/solicitar_marcacao', methods=['POST'])
@login_required
def solicitar_marcacao(id_postagem):
    postagem = Postagem.query.get_or_404(id_postagem)

    print(
        f"DEBUG MARCACAO SOLICITADA -> postagem.id={postagem.id} | "
        f"usuario_id(marcado)={current_user.id} (@{current_user.username}) | "
        f"solicitante_id(dono_post)={postagem.id_usuario}"
    )

    if postagem.id_usuario == current_user.id:
        return jsonify({'status': 'error', 'message': 'Você não pode se marcar na sua própria publicação.'}), 400

    ja_existe = MarcacaoPostagem.query.filter_by(
        postagem_id=postagem.id,
        usuario_id=current_user.id,
        solicitante_id=postagem.id_usuario
    ).first()

    if ja_existe:
        if ja_existe.status in ['pendente', 'aceito']:
            return jsonify({'status': 'success', 'message': 'Solicitação já enviada ou aprovada!'})

        if ja_existe.status in ['recusado', 'rejeitado']:
            return jsonify({
                'status': 'error',
                'message': 'Sua solicitação para esta publicação foi recusada.'
            }), 403

        ja_existe.status = 'pendente'
        ja_existe.usuario_id = current_user.id
        ja_existe.solicitante_id = postagem.id_usuario
    else:
        nova_marcacao = MarcacaoPostagem(
            postagem_id=postagem.id,
            usuario_id=current_user.id,
            solicitante_id=postagem.id_usuario,
            status='pendente'
        )
        database.session.add(nova_marcacao)

    # Notificação direcionada ao dono da publicação (postagem.id_usuario)
    # informando que o usuário marcado (current_user.id) solicitou identificação
    notif_existente = Notificacao.query.filter_by(
        id_usuario_destino=postagem.id_usuario,
        id_usuario_origem=current_user.id,
        id_postagem_referencia=postagem.id,
        tipo='solicitacao_marcacao',
        lida=False
    ).first()

    if not notif_existente:
        nova_notificacao = Notificacao(
            id_usuario_destino=postagem.id_usuario,
            id_usuario_origem=current_user.id,
            id_postagem_referencia=postagem.id,
            mensagem=f"@{current_user.username} solicitou identificação em sua publicação.",
            tipo='solicitacao_marcacao',
            lida=False
        )
        database.session.add(nova_notificacao)

    try:
        database.session.commit()
        return jsonify({'status': 'success', 'message': 'Solicitação enviada!'})
    except Exception as e:
        database.session.rollback()
        print(f"Erro ao salvar solicitação de marcação: {e}")
        return jsonify({'status': 'error', 'message': 'Erro ao registrar solicitação.'}), 500


@current_app.route('/remover_minha_marcacao/<int:id_post>', methods=['POST'])
@login_required
def remover_minha_marcacao(id_post):
    """
    Direito ao Esquecimento: Remove qualquer vínculo ou solicitação entre
    o usuário logado e a postagem específica.
    """
    # Localiza o vínculo na tabela controladora
    vinc_marcacao = MarcacaoPostagem.query.filter_by(
        postagem_id=id_post,
        usuario_id=current_user.id
    ).first()

    if vinc_marcacao:
        try:
            database.session.delete(vinc_marcacao)
            database.session.commit()
            flash("Sua identificação foi removida desta memória.", "success")
        except Exception as e:
            database.session.rollback()
            print(f"Erro ao remover marcação: {e}")
            flash("Erro ao processar a remoção da marcação.", "danger")
    else:
        flash("Nenhuma identificação ativa ou pendente foi encontrada.", "warning")

    return redirect(request.referrer or url_for('dashboard'))


@current_app.route('/marcacao/<int:id_marcacao>/aceitar', methods=['POST'])
@login_required
def aceitar_marcacao(id_marcacao):
    """O dono da postagem aprova a marcação solicitada por outro usuário."""
    from feedin import database
    from feedin.models import MarcacaoPostagem, Postagem, Notificacao
    from datetime import datetime

    marcacao = database.get_or_404(MarcacaoPostagem, id_marcacao)
    post = database.get_or_404(Postagem, marcacao.postagem_id)

    if post.id_usuario != current_user.id:
        flash("Você não tem permissão para gerenciar marcações nesta publicação.", "danger")
        return redirect(url_for('dashboard'))

    try:
        # 1. Atualiza o status da marcação para ativo (Isso DEVE salvar)
        marcacao.status = 'aceito'

        # 2. Tenta dar baixa na notificação de solicitação antiga, se ela existir
        notif_solicitacao = Notificacao.query.filter_by(
            id_usuario_destino=current_user.id,
            id_usuario_origem=marcacao.usuario_id,
            id_postagem_referencia=marcacao.postagem_id,
            tipo='marcacao',
            lida=False
        ).first()

        if notif_solicitacao:
            notif_solicitacao.lida = True

        # 3. Gerar a nova notificação de confirmação (Fora do IF anterior)
        username_marcado = marcacao.usuario.username if hasattr(marcacao, 'usuario') and marcacao.usuario else 'usuário'

        # Criamos o objeto sem passar NENHUM campo de data explicitamente.
        # Deixamos o banco usar o 'default=datetime.utcnow' que está no seu models.py
        notif_confirmacao = Notificacao(
            id_usuario_destino=current_user.id,
            id_usuario_origem=marcacao.usuario_id,
            id_postagem_referencia=post.id,
            mensagem=f"aceitou a identificação de @{username_marcado} nesta memória.",
            tipo='marcacao',
            lida=True
        )
        database.session.add(notif_confirmacao)

        # 🔄 Força a gravação isolada dos estados
        database.session.flush()
        database.session.commit()

        flash("A marcação foi aceita e integrada à história desta memória!", "success")

    except Exception as e:
        database.session.rollback()
        database.session.remove()
        print(f"\n🚨 [ERRO NO COMMIT DA MARCAÇÃO]: {e}")
        flash("Erro ao processar a aprovação.", "danger")

    return redirect(request.referrer or url_for('dashboard'))


@current_app.route('/marcacao/<int:id_marcacao>/recusar', methods=['POST'])
@login_required
def recusar_marcacao(id_marcacao):
    """O dono da postagem rejeita a solicitação de marcação.
    Apenas limpa o post, SEM quebrar a conexão (amizade) deles na Teia!"""
    from feedin import database
    from feedin.models import MarcacaoPostagem, Postagem, Notificacao

    marcacao = database.get_or_404(MarcacaoPostagem, id_marcacao)
    post = database.get_or_404(Postagem, marcacao.postagem_id)

    if post.id_usuario != current_user.id:
        flash("Você não tem permissão para gerenciar marcações nesta publicação.", "danger")
        return redirect(url_for('dashboard'))

    # 1. Atualiza o status da marcação para recusado (regra definitiva)
    marcacao.status = 'recusado'

    # 2. Localiza e marca a notificação de solicitação como lida para sumir do painel
    notif_solicitacao = Notificacao.query.filter_by(
        id_usuario_destino=current_user.id,
        id_usuario_origem=marcacao.usuario_id,
        id_postagem_referencia=marcacao.postagem_id,
        tipo='marcacao',
        lida=False
    ).first()

    if notif_solicitacao:
        notif_solicitacao.lida = True

    try:
        database.session.flush()
        database.session.commit()
        flash("A solicitação de marcação foi recusada.", "info")
    except Exception as e:
        database.session.rollback()
        database.session.remove()
        print(f"🚨 [ERRO AO RECUSAR MARCAÇÃO]: {e}")
        flash("Erro ao processar a recusa.", "danger")

    return redirect(request.referrer or url_for('dashboard'))


from flask import jsonify  # Certifique-se de que o jsonify está importado no topo do arquivo
from flask_login import current_user

def obter_publicidade_contextual(pub, local_contexto_id=None):
    """
    O Motor de Vanguarda do FeedIn: Cruza as tags do post com as tags que o
    usuário logado segue para entregar anúncios 100% personalizados e sem ofuscamento.
    """
    with database.session.no_autoflush:
        tags_do_post = []

        # 1. CAPTURA AS TAGS DO POST
        if hasattr(pub, 'tags_afinidade') and pub.tags_afinidade is not None:
            tags_do_post = pub.tags_afinidade.all() if hasattr(pub.tags_afinidade, 'all') else pub.tags_afinidade
        elif hasattr(pub, 'tags') and pub.tags is not None:
            tags_do_post = pub.tags.all() if hasattr(pub.tags, 'all') else pub.tags
        elif hasattr(pub, 'postagem') and hasattr(pub.postagem, 'tags_afinidade') and pub.postagem.tags_afinidade is not None:
            tags_do_post = pub.postagem.tags_afinidade.all() if hasattr(pub.postagem.tags_afinidade, 'all') else pub.postagem.tags_afinidade
        elif hasattr(pub, 'objeto_original') and hasattr(pub.objeto_original, 'tags_afinidade') and pub.objeto_original.tags_afinidade is not None:
            tags_do_post = pub.objeto_original.tags_afinidade.all() if hasattr(pub.objeto_original.tags_afinidade, 'all') else pub.objeto_original.tags_afinidade

        if not tags_do_post and hasattr(pub, 'id_postagem'):
            from feedin.models import Postagem
            post_real = Postagem.query.get(pub.id_postagem)
            if post_real and post_real.tags_afinidade:
                tags_do_post = post_real.tags_afinidade.all() if hasattr(post_real.tags_afinidade, 'all') else post_real.tags_afinidade

        if not tags_do_post:
            return None

        tag_vencedora = None

        # 2. O FILTRO DE AFINIDADE DO USUÁRIO
        try:
            from flask_login import current_user
            if current_user and current_user.is_authenticated:
                if hasattr(current_user, 'tags_seguidas') and current_user.tags_seguidas:
                    tags_usuario = current_user.tags_seguidas.all() if hasattr(current_user.tags_seguidas, 'all') else current_user.tags_seguidas
                    ids_tags_usuario = [t.id for t in tags_usuario if t is not None]
                    tags_em_comum = [t for t in tags_do_post if t and t.id in ids_tags_usuario]

                    if tags_em_comum:
                        tag_vencedora = random.choice(tags_em_comum)
        except Exception:
            pass

        if not tag_vencedora and tags_do_post:
            tag_vencedora = random.choice([t for t in tags_do_post if t is not None])

        if not tag_vencedora:
            return None

        # 3. BUSCA SELETIVA COM FILTRO DE CONCORRÊNCIA
        from feedin.models import LocalAnuncio, Local

        categoria_bloqueada_id = None
        if local_contexto_id:
            local_atual = Local.query.get(local_contexto_id)
            if local_atual:
                categoria_bloqueada_id = local_atual.id_categoria_principal

        query_anuncios = LocalAnuncio.query.filter(
            LocalAnuncio.taxonomia_id == tag_vencedora.id,
            LocalAnuncio.status == 'ativo'
        )

        if local_contexto_id and categoria_bloqueada_id:
            query_anuncios = query_anuncios.join(Local, LocalAnuncio.local_id == Local.id).filter(
                database.or_(
                    LocalAnuncio.local_id == local_contexto_id,
                    Local.id_categoria_principal != categoria_bloqueada_id
                )
            )

        anuncios_brutos = query_anuncios.order_by(func.random()).all()

        if not anuncios_brutos:
            ids_restantes = [t.id for t in tags_do_post if t and t.id != tag_vencedora.id]

            if ids_restantes:
                query_contingencia = LocalAnuncio.query.filter(
                    LocalAnuncio.taxonomia_id.in_(ids_restantes),
                    LocalAnuncio.status == 'ativo'
                )

                if local_contexto_id and categoria_bloqueada_id:
                    query_contingencia = query_contingencia.join(Local, LocalAnuncio.local_id == Local.id).filter(
                        database.or_(
                            LocalAnuncio.local_id == local_contexto_id,
                            Local.id_categoria_principal != categoria_bloqueada_id
                        )
                    )

                anuncios_brutos = query_contingencia.order_by(func.random()).all()

                if anuncios_brutos:
                    from feedin.models import Taxonomia
                    tag_vencedora = Taxonomia.query.get(anuncios_brutos[0].taxonomia_id)

        if not anuncios_brutos:
            return None

        # FILTRAGEM PATROCINADOS VS BRUTOS
        anuncios_pagos = [a for a in anuncios_brutos if hasattr(a, 'plano_marketing') and a.plano_marketing == 'patrocinado']
        anuncios_filtrados = anuncios_pagos if anuncios_pagos else anuncios_brutos

        anuncio_destaque = anuncios_filtrados[0]
        id_empresa_destaque = getattr(anuncio_destaque, 'local_id', None)

        anuncio_destaque.tag_referencia_nome = tag_vencedora.nome if tag_vencedora else "Memória"

        textos_parceria = (
            f"Esse lugar faz parte da história viva de Piracicaba e apoia o resgate de memórias sobre {anuncio_destaque.tag_referencia_nome}!",
            f"Quem é daqui conhece! Esse parceiro fecha com o FeedIn no segmento de {anuncio_destaque.tag_referencia_nome}.",
            f"Tradicional em nossa região, este local apoia a salvaguarda das nossas histórias de {anuncio_destaque.tag_referencia_nome}!",
            f"Valorize o comércio local! Esse parceiro apoia a nossa comunidade e se destaca em {anuncio_destaque.tag_referencia_nome}."
        )
        anuncio_destaque.texto_formatado = random.choice(textos_parceria)

        # SEPARAÇÃO DE CONCORRENTES DISCRETOS
        empresas_concorrentes = set()
        outros_parceiros_unicos = []

        for a in anuncios_filtrados:
            id_empresa_atual = getattr(a, 'local_id', None)
            if id_empresa_atual and id_empresa_atual != id_empresa_destaque:
                if id_empresa_atual not in empresas_concorrentes:
                    empresas_concorrentes.add(id_empresa_atual)
                    outros_parceiros_unicos.append(a)

        anuncio_destaque.mais_x = len(empresas_concorrentes)
        anuncio_destaque.outros_parceiros = outros_parceiros_unicos

        # =========================================================================
        # 🚀 ATUALIZAÇÃO ATÔMICA REAL (CORRIGIDA E DENTRO DO FLUXO)
        # =========================================================================
        try:
            # 1. Atualiza em memória para exibição imediata no front-end atual
            anuncio_destaque.visualizacoes += 1

            # 2. Executa a query de update direto na conexão SQL, ignorando o mapa de sessão (Evita o Autoflush)
            database.session.query(LocalAnuncio).filter(LocalAnuncio.id == anuncio_destaque.id).update(
                {"visualizacoes": LocalAnuncio.visualizacoes + 1},
                synchronize_session=False
            )
        except Exception as e:
            # Silencioso no ambiente de produção, mas visível no console do PyCharm
            print(f"Erro ao computar visualização de forma assíncrona: {e}")
        # =========================================================================
        anuncio_destaque.is_flyer_nativo = True
        return anuncio_destaque


@current_app.route('/feed')
@login_required
def exibir_feed():
    # 1. Busca as postagens reais do banco
    postagens_do_feed = Postagem.query.filter_by(ativo=True).order_by(Postagem.data_criacao.desc()).all()

    print("\n" + "=" * 50)
    print(f"!!! [DEBUG] ROTA REAL ACESSADA !!! Total de posts: {len(postagens_do_feed)}")
    print("=" * 50 + "\n")

    for post in postagens_do_feed:
        anuncio_encontrado = obter_publicidade_contextual(post)
        if anuncio_encontrado:
            post.anuncio = anuncio_encontrado

    # --- CAPTURAR AMIGOS ANIVERSARIANTES ---
    atividades_aniversario = []
    if current_user.is_authenticated:
        conexoes_aceitas = Conexoes.query.filter(
            (Conexoes.status == 'aceito') &
            ((Conexoes.id_remetente == current_user.id) | (Conexoes.id_destinatario == current_user.id))
        ).all()

        amigos_ids = [cx.id_destinatario if cx.id_remetente == current_user.id else cx.id_remetente for cx in
                      conexoes_aceitas]

        if amigos_ids:
            hoje = datetime.now().date()
            amigos = Usuario.query.filter(Usuario.id.in_(amigos_ids)).all()
            for amigo in amigos:
                # --- LINHA DE TESTE FORÇADO ---
                # Descomente a linha abaixo para ignorar a data real e forçar o primeiro amigo a ser aniversariante:
                # amigo.perfil.data_nascimento = hoje

                if amigo.perfil and amigo.perfil.data_nascimento:
                    try:
                        nasc_este_ano = amigo.perfil.data_nascimento.replace(year=hoje.year)
                    except ValueError:
                        nasc_este_ano = amigo.perfil.data_nascimento.replace(year=hoje.year, day=28)

                    if nasc_este_ano == hoje:
                        print(f"[DEBUG PYTHON] Aniversariante encontrado hoje: @{amigo.username}")
                        atividades_aniversario.append({
                            'id': f"niver-{amigo.id}",
                            'tipo_customizado': 'aniversario',
                            'amigo_objeto': amigo,
                            'id_conexao': None,
                            'dados_conexao': None,
                            'dados_marcacao': None,
                            'anuncio': None
                        })

    # Unifica no topo do feed
    postagens_do_feed = atividades_aniversario + postagens_do_feed

    print(f"--- [DEBUG] TOTAL ENVIADO AO TEMPLATE: {len(postagens_do_feed)} itens ---")

    return render_template('feed.html', atividade_lista=postagens_do_feed)


@current_app.route('/anuncio/clique/<int:anuncio_id>')
@login_required
def registrar_clique(anuncio_id):
    # 1. Recupera o anúncio clicado
    anuncio = LocalAnuncio.query.get_or_404(anuncio_id)

    # 2. Captura os parâmetros contextuais enviados pelo HTML
    origem = request.args.get('origem', 'flyer')  # Padrão assume flyer se falhar
    tag_id = request.args.get('tag_id', anuncio.taxonomia_id)

    # 3. Alimenta o motor de BI salvando a ocorrência exata
    novo_clique = AnuncioClique(
        anuncio_id=anuncio.id,
        usuario_id=current_user.id,
        taxonomia_id=tag_id,
        origem_clique=origem
    )

    database.session.add(novo_clique)

    try:
        database.session.commit()
    except Exception as e:
        database.session.rollback()
        # Logamos o erro silenciosamente para não quebrar a experiência do usuário
        print(f"Erro ao computar clique de BI: {str(e)}")

    # 4. REDIRECIONAMENTO RETILÍNEO ADAPTADO:
    # Se o anúncio tiver a nova coluna 'url_destino' preenchida, leva para o link externo (WhatsApp/Insta).
    # Se por acaso estiver vazia (fallback de segurança), ele usa o perfil interno como plano B.
    if hasattr(anuncio, 'url_destino') and anuncio.url_destino:
        return redirect(anuncio.url_destino)

    # Fallback de segurança original que você já tinha estruturado
    return redirect(url_for('ver_perfil', usuario_id=anuncio.local_id))


@current_app.route("/consertar-banco")
@login_required
def consertar_banco_seguro():
    # Garante que só você (Carlos) tenha acesso, baseado no seu nível de admin
    if current_user.nivel_acesso < 10:
        return "Acesso negado", 403

    from feedin.models import Postagem, database

    regras = [
        {"ids": range(1, 13), "local": 362},
        {"ids": range(13, 19), "local": 500},
        {"ids": range(19, 29), "local": 668},
        {"ids": range(31, 68), "local": 669},
        {"ids": range(68, 81), "local": 672},
        {"ids": range(81, 90), "local": 670},
        {"ids": range(90, 96), "local": 474},
        {"ids": [96], "local": 670},
        {"ids": range(97, 107), "local": 669},
        {"ids": range(107, 124), "local": 671}
    ]

    linhas_alteradas = 0

    try:
        for regra in regras:
            # O .update(..., synchronize_session=False) é ultra veloz e ignora o autoflush
            linhas = database.session.query(Postagem).filter(
                Postagem.id.in_(list(regra["ids"]))
            ).update(
                {Postagem.id_local: regra["local"]},
                synchronize_session=False
            )
            linhas_alteradas += linhas

        database.session.commit()
        return f"Sucesso total! {linhas_alteradas} postagens foram devidamente salvas diretamente via navegador."

    except Exception as e:
        database.session.rollback()
        return f"Erro crítico durante a atualização: {e}", 500


# feedin/routes/locais.py (ou no seu módulo correspondente)
from flask import render_template, redirect, url_for, flash, request
from flask_login import login_required, current_user
from feedin.models import database, Local
from werkzeug.utils import secure_filename
import os

# Pasta protegida na raiz da VPS
UPLOAD_COMPLIANCE_DIR = os.path.join(os.getcwd(), 'storage', 'compliance')
os.makedirs(UPLOAD_COMPLIANCE_DIR, exist_ok=True)


@current_app.route('/local/<int:id_local>/reivindicar/enviar', methods=['POST'])
@login_required
def enviar_documentos_homologacao(id_local):
    local = Local.query.get_or_404(id_local)

    # 🚨 SEGURANÇA 1: Trava de nível. Apenas usuário comum (Nível 10) faz o pleito
    if current_user.nivel_acesso != 10:
        flash("Seu nível de acesso atual não permite realizar esta ação.", "warning")
        return redirect(url_for('detalhe_local', id_local=local.id))

    # 🚨 SEGURANÇA 2: Se já tiver dono, bloqueia
    if local.id_empreendedor is not None:
        flash("Este estabelecimento já possui um administrador validado.", "danger")
        return redirect(url_for('detalhe_local', id_local=local.id))

    # Captura os arquivos do formulário HTML
    file_endereco = request.files.get('comprovante_endereco')
    file_cnpj = request.files.get('cnpj_social')

    if not file_endereco or not file_cnpj:
        flash("É obrigatório enviar ambos os documentos para análise.", "danger")
        return redirect(url_for('detalhe_local', id_local=local.id))

    # Define extensões e renomeia os arquivos para evitar conflitos no Linux/VPS
    ext_end = os.path.splitext(secure_filename(file_endereco.filename))[1]
    ext_cnpj = os.path.splitext(secure_filename(file_cnpj.filename))[1]

    nome_end = f"local_{local.id}_endereco_{int(datetime.now().timestamp())}{ext_end}"
    nome_cnpj = f"local_{local.id}_cnpj_{int(datetime.now().timestamp())}{ext_cnpj}"

    # Caminho final absoluto na VPS
    path_end = os.path.join(UPLOAD_COMPLIANCE_DIR, nome_end)
    path_cnpj = os.path.join(UPLOAD_COMPLIANCE_DIR, nome_cnpj)

    try:
        # Salva fisicamente na pasta privada
        file_endereco.save(path_end)
        file_cnpj.save(path_cnpj)

        # Registra o trâmite na nova tabela física que criamos
        novo_tramite = ModHomologacaoEmpresa(
            id_local=local.id,
            path_comprovante_endereco=nome_end,
            path_cartao_cnpj_ou_social=nome_cnpj,  # Batido com seu modelo!
            status_auditoria='pendente'
        )
        database.session.add(novo_tramite)

        # 🏗️ ATIVA O PRÉDIO EM CONSTRUÇÃO: Muda o status operacional do Local
        local.status_operacional = 'em_construcao'

        database.session.commit()
        flash("Documentação enviada com sucesso! Aguarde a validação interna.", "success")

    except Exception as e:
        database.session.rollback()
        flash(f"Erro ao salvar documentos: {e}", "danger")
        return redirect(url_for('main.reivindicar_local', id_local=local.id))

    # Redireciona o usuário para a tela de espera "24h" na área pública
    return redirect(url_for('main.status_reivindicacao', id_local=local.id))


# CONECTAR USUÁRIOS SILENCIOSAMENTE, UTILIZANDO QR CODE "


def _registrar_solicitacao_conexao(id_remetente, id_destinatario):
    if not id_remetente or not id_destinatario or id_remetente == id_destinatario:
        return False

    try:
        existente = Conexoes.query.filter(
            or_(
                and_(
                    Conexoes.id_remetente == id_remetente,
                    Conexoes.id_destinatario == id_destinatario
                ),
                and_(
                    Conexoes.id_remetente == id_destinatario,
                    Conexoes.id_destinatario == id_remetente
                )
            ),
            Conexoes.status.in_(['pendente', 'aceito'])
        ).first()

        if existente:
            return False

        nova_conexao = Conexoes(
            id_remetente=id_remetente,
            id_destinatario=id_destinatario,
            status='pendente'
        )
        database.session.add(nova_conexao)
        database.session.commit()
        return True
    except Exception as exc:
        database.session.rollback()
        print(f"[ERRO QR CONEXAO] Falha ao gravar em Conexoes: {exc}")
        return False


def _resolver_resposta_cadastro(id_padrinho):
    endpoint_cadastro = 'cadastro_usuario'
    if endpoint_cadastro not in current_app.view_functions:
        for candidato in ('auth.cadastro_usuario', 'cadastro', 'auth.cadastro', 'login'):
            if candidato in current_app.view_functions:
                endpoint_cadastro = candidato
                break
        else:
            endpoint_cadastro = None

    destino = url_for(endpoint_cadastro) if endpoint_cadastro else '/'
    resposta = make_response(redirect(destino))
    resposta.set_cookie(
        'feedin_indicador_id',
        str(id_padrinho),
        max_age=30 * 24 * 60 * 60,
        httponly=True,
        samesite='Lax',
        path='/'
    )
    return resposta


@current_app.route('/conectar/<int:id_padrinho>')
def conectar_silencioso(id_padrinho):
    Usuario.query.get_or_404(id_padrinho)
    resposta = make_response(redirect('/'))
    resposta.set_cookie(
        'feedin_indicador_id',
        str(id_padrinho),
        max_age=30 * 24 * 60 * 60,
        httponly=True,
        samesite='Lax',
        path='/'
    )

    if current_user.is_authenticated and current_user.id != id_padrinho:
        _registrar_solicitacao_conexao(
            id_remetente=current_user.id,
            id_destinatario=id_padrinho
        )

    return resposta


@current_app.route('/convite/<int:id_padrinho>')
def processar_convite_unificado(id_padrinho):
    destinatario = Usuario.query.get_or_404(id_padrinho)

    if current_user.is_authenticated:
        if current_user.id == destinatario.id:
            return render_template(
                'qr_conexao_confirmacao.html',
                destinatario=destinatario,
                estado_conexao='proprio_perfil',
                ja_logado=True
            )

        criada = _registrar_solicitacao_conexao(
            id_remetente=current_user.id,
            id_destinatario=destinatario.id
        )

        # Verifica se já estava aceita ou pendente caso _registrar_solicitacao_conexao tenha retornado False
        vinculo = Conexoes.query.filter(
            or_(
                and_(
                    Conexoes.id_remetente == current_user.id,
                    Conexoes.id_destinatario == destinatario.id
                ),
                and_(
                    Conexoes.id_remetente == destinatario.id,
                    Conexoes.id_destinatario == current_user.id
                )
            )
        ).order_by(Conexoes.id.desc()).first()

        if criada:
            estado_conexao = 'enviada'
        elif vinculo and vinculo.status == 'aceito':
            estado_conexao = 'ja_conectado'
        else:
            estado_conexao = 'ja_pendente'

        return render_template(
            'qr_conexao_confirmacao.html',
            destinatario=destinatario,
            estado_conexao=estado_conexao,
            ja_logado=True
        )

    resposta = make_response(render_template(
        'qr_conexao_confirmacao.html',
        destinatario=destinatario,
        estado_conexao='aguardando_cadastro',
        ja_logado=False
    ))
    resposta.set_cookie(
        'feedin_indicador_id',
        str(destinatario.id),
        max_age=30 * 24 * 60 * 60,
        httponly=True,
        samesite='Lax',
        path='/'
    )
    return resposta


def criar_conexao(id_remetente, id_destinatario):
    return _registrar_solicitacao_conexao(id_remetente, id_destinatario)
@current_app.route('/hub', methods=['GET'])  # Ou @empresa_bp.route / @main_bp.route conforme seu app
@login_required
def central_hub():
    """
    🏢 CENTRAL DE MÓDULOS ECOSSISTÊMICA (HUB DINÂMICO)
    --------------------------------------------------------------------------------------
    Varre estritamente os vínculos do CPF logado na tabela ModVinculoModulo,
    executa o gatilho de sincronização híbrida (Core + Módulos) e monta os cards.
    """

    # 🛡️ GATILHO DE UNIFICAÇÃO HÍBRIDA (Ponto X estabelecido)
    # Sempre que o usuário entra no Hub, o sistema consolida avaliações e vínculos pendentes dos módulos ao Core
    try:
        sincronizar_perfil_modulos_com_core(current_user)
    except Exception as e:
        print(f"[ERRO DE SINCRONIZAÇÃO HÍBRIDA NO HUB]: {e}")

    # 1. Sinaliza o ambiente HUB na sessão para controle de retorno flutuante
    session['navegacao_via_hub'] = True

    # 2. Resgata o CPF Hash da entidade autenticada
    cliente_cpf_hash = getattr(current_user, 'cpf_hash', None)

    if not cliente_cpf_hash:
        flash("Não foi possível identificar seu perfil civil de acessos.", "warning")
        return redirect(url_for('auth.login'))

    # 3. Varredura Estrita: Quais módulos este CPF possui vínculo ATIVO?
    vinculos_ativos = ModVinculoModulo.query.filter_by(
        cpf_hash=cliente_cpf_hash,
        ativo=True
    ).all()

    slugs_autorizados = [v.modulo_slug for v in vinculos_ativos]

    # 4. Cruzamento com o Catálogo do Sistema (ModulosSistema)
    modulos_cards = []
    if slugs_autorizados:
        modulos_db = ModulosSistema.query.filter(
            ModulosSistema.slug.in_(slugs_autorizados),
            ModulosSistema.ativo == True
        ).all()

        cores_padrao = {
            'agenda': '#0ea5e9',
            'empresa': '#f59e0b',
            'venda_convites': '#8b5cf6',
            'cardapio_online': '#10b981'
        }

        # 5. Montagem do payload consumido pelo Jinja
        for mod in modulos_db:
            try:
                url_destino = url_for('auth.login', modulo=mod.slug, origem='hub')
            except Exception:
                url_destino = f"/auth/login?modulo={mod.slug}&origem=hub"

            modulos_cards.append({
                'nome': mod.nome or mod.slug.capitalize(),
                'descricao': getattr(mod, 'descricao', None) or f"Acesse o ambiente do módulo {mod.nome}.",
                'icone': getattr(mod, 'icone', None) or 'bi-grid-fill',
                'cor': getattr(mod, 'cor', None) or cores_padrao.get(mod.slug, '#3b82f6'),
                'url': url_destino
            })

    # 🎯 Renderização direta para o template do Hub
    return render_template(
        'hub_concentrador.html',
        modulos=modulos_cards
    )


def sincronizar_perfil_modulos_com_core(usuario_core):
    """
    Varre o ecossistema de módulos utilizando o cpf_hash do usuário do Core,
    vinculando ModCadastroCliente, EseAvaliacaoEmpresa e consolidando identidades.
    """
    cpf_hash_core = None
    if usuario_core.perfil and hasattr(usuario_core.perfil, 'cpf_hash'):
        cpf_hash_core = usuario_core.perfil.cpf_hash

    if not cpf_hash_core:
        return

    # 1. Localiza registros em ModCadastroCliente que possuem o mesmo cpf_hash mas estão órfãos de usuario_id

    clientes_modulos = ModCadastroCliente.query.filter_by(
        cpf_hash=cpf_hash_core,
        usuario_id=None
    ).all()

    for cliente_mod in clientes_modulos:
        # A. Vincula o cliente do módulo ao usuário oficial do Core
        cliente_mod.usuario_id = usuario_core.id

        # B. Atualiza as avaliações da empresa (EseAvaliacaoEmpresa) que estavam ligadas ao ID do módulo
        avaliacoes = EseAvaliacaoEmpresa.query.filter_by(cliente_id=cliente_mod.id, usuario_core_id=None).all()
        for av in avaliacoes:
            av.usuario_core_id = usuario_core.id
            av.cpf_hash = cpf_hash_core

    database.session.commit()


@current_app.context_processor
def injetar_identidade_visual_modulo():
    """
    🎛️ INJETOR CENTRAL DE CONTEXTO: Roda a cada requisição e define, baseado na URL,
    qual é a cor ativa que o layout pai (base_empresa, base_auth, etc) deve vestir.
    """
    cor_padrao = '#111827'
    try:
        caminho_limpo = request.path.strip('/')
        primeiro_segmento = caminho_limpo.split('/')[0] if caminho_limpo else None

        if primeiro_segmento:
            modulo = ModulosSistema.query.filter_by(slug=primeiro_segmento, ativo=True).first()
            if modulo:
                return dict(cor_ativa_sistema=modulo.cor_hex)
    except Exception as e:
        print(f"⚠️ [CONTEXT PROCESSOR] Erro ao ler cor do módulo: {e}")

    return dict(cor_ativa_sistema=cor_padrao)


"""
==========================================================================================
📌 UTILITÁRIOS: AUTOMAÇÃO DE CALENDÁRIO CIVIL & HIGIENIZAÇÃO DE BANCO DE DADOS
==========================================================================================
Este arquivo contém as rotinas automáticas de sustentação do ecossistema de tempo.
Sua principal função é manter a tabela 'cadastro_feriado' populada de forma enxuta,
garantindo que o banco de dados não sofra com dados redundantes ou esquecimento humano.

Estratégias Aplicadas:
  - Consumo assíncrono/síncrono da BrasilAPI baseada em dados oficiais do governo.
  - Varredura de anos passados para deleção automática (Higienização sob demanda).
==========================================================================================
"""

def popular_feriados_ano_corrente(ano=None):
    """
    🚀 ALIMENTAÇÃO AUTOMÁTICA DE CALENDÁRIO VIA API PÚBLICA
    --------------------------------------------------------------------------------------
    Consome o endpoint da BrasilAPI para o ano vigente. Faz a conversão das strings de
    data para objetos nativos 'Date' do Python e faz a checagem de existência atômica
    para impedir a duplicação de dados nas tabelas do sistema.
    """
    if ano is None:
        ano = datetime.now().year

    url = f"https://brasilapi.com.br/api/feriados/v1/{ano}"

    try:
        response = requests.get(url, timeout=10)
        if response.status_code != 200:
            print(f"[-] Falha na comunicação com BrasilAPI. Status: {response.status_code}")
            return False

        feriados_api = response.json()
        novos_registros = 0

        for f in feriados_api:
            data_formatada = datetime.strptime(f['date'], "%Y-%m-%d").date()
            feriado_existe = CadastroFeriado.query.filter_by(data=data_formatada).first()

            if not feriado_existe:
                novo_feriado = CadastroFeriado(
                    nome=f['name'],
                    data=data_formatada,
                    abrangencia='nacional',
                    localidade='BR'
                )
                database.session.add(novo_feriado)
                novos_registros += 1

        if novos_registros > 0:
            database.session.commit()
            print(f"[+] Sucesso! {novos_registros} feriados nacionais de {ano} integrados ao banco.")
        else:
            print("[*] Calendário do ano vigente já estava totalmente atualizado.")

        return True

    except Exception as e:
        database.session.rollback()
        print(f"[-] Erro crítico na rotina de automação de calendário: {str(e)}")
        return False


def limpar_feriados_antigos():
    """
    🧹 HIGIENIZAÇÃO DE BANCO DE DADOS (ANTI-ACÚMULO DE RESÍDUOS ELETRÔNICOS)
    --------------------------------------------------------------------------------------
    Executa a remoção completa de registros de feriados de anos que já se passaram.
    Garante o cumprimento do padrão enxuto acordado na arquitetura do FeedIn.
    """
    ano_atual = datetime.now().year
    try:
        database.session.query(CadastroFeriado).filter(
            CadastroFeriado.data < datetime(ano_atual, 1, 1).date()
        ).delete()
        database.session.commit()
        print("[+] Higienização de calendário concluída. Banco limpo e otimizado.")
    except Exception as e:
        database.session.rollback()
        print(f"[-] Falha ao expurgar resíduos de anos anteriores: {str(e)}")


@current_app.route('/core/admin/pendencias', methods=['GET'])
@login_required
def listar_pendencias():
    """
    Painel central do Core para o staff visualizar ações pendentes em todos os módulos.
    """
    departamento_codigo = request.args.get('departamento')
    status = request.args.get('status', 'pendente')

    query = CoreAcaoPendente.query.filter_by(status=status)
    if departamento_codigo:
        depto = CoreDepartamento.query.filter_by(codigo=departamento_codigo).first()
        if depto:
            query = query.filter_by(departamento_id=depto.id)

    pendencias = query.order_by(CoreAcaoPendente.criado_em.desc()).all()
    departamentos = CoreDepartamento.query.filter_by(ativo=True).all()

    # 🎯 SEPARAÇÃO DINÂMICA PARA AS SEÇÕES 6 (HOMOLOGAÇÃO) E 7 (SUPORTE / DEPARTAMENTOS)
    pendencias_homologacao = []
    pendencias_suporte = []

    for p in pendencias:
        # Verifica se é homologação da empresa (módulo 'empresa' sem origem explícita de suporte no payload)
        is_homologacao = (
                p.modulo and p.modulo.slug == 'empresa' and
                not (p.payload_dados and p.payload_dados.get('origem') == 'suporte_balcao')
        )

        if is_homologacao:
            pendencias_homologacao.append(p)
        else:
            pendencias_suporte.append(p)

    # 🔍 PRINT DE DIAGNÓSTICO RÁPIDO NO TERMINAL DO PYCHARM
    print(
        f"\n[DEBUG PENDÊNCIAS] Total: {len(pendencias)} | Homologações: {len(pendencias_homologacao)} | Suporte: {len(pendencias_suporte)} (Status='{status}', Depto='{departamento_codigo}')\n")

    return render_template(
        'admin/admin_pendencias.html',  # Ou ajuste o caminho do template se for 'core/admin/admin_pendencias.html'
        pendencias=pendencias,
        pendencias_homologacao=pendencias_homologacao,
        pendencias_suporte=pendencias_suporte,
        departamentos=departamentos,
        departamento_atual=departamento_codigo,
        status_atual=status
    )


@current_app.route('/core/admin/departamentos/salvar', methods=['POST'])
@login_required
@apenas_admin
def admin_salvar_departamento():
    """Cria um novo departamento ou atualiza um existente."""
    depto_id = request.form.get('departamento_id')  # Vazio se for novo
    codigo = request.form.get('codigo', '').strip().lower()
    nome = request.form.get('nome', '').strip()
    descricao = request.form.get('descricao', '').strip()

    try:
        if depto_id:
            # Edição
            depto = CoreDepartamento.query.get_or_404(depto_id)
            depto.codigo = codigo
            depto.nome = nome
            depto.descricao = descricao
            flash(f"Departamento '{nome}' atualizado com sucesso!", "success")
        else:
            # Criação
            novo_depto = CoreDepartamento(
                codigo=codigo,
                nome=nome,
                descricao=descricao,
                ativo=True
            )
            database.session.add(novo_depto)
            flash(f"Departamento '{nome}' criado com sucesso!", "success")

        database.session.commit()
    except Exception as e:
        database.session.rollback()
        flash(f"Erro ao salvar departamento (verifique se o código é único): {e}", "danger")

    return redirect(url_for('admin_sistema'))


@current_app.route('/core/admin/staff/salvar/<int:usuario_id>', methods=['POST'])
@login_required
@apenas_admin
def admin_salvar_staff(usuario_id):
    """
    Cria ou atualiza o perfil de Staff do Core atrelado ao usuario_id informado.
    """
    usuario_alvo = Usuario.query.get_or_404(usuario_id)

    email_profissional = request.form.get('email_profissional', '').strip()
    whatsapp = request.form.get('whatsapp', '').strip()
    cargo = request.form.get('cargo', '').strip()
    rede_social_url = request.form.get('rede_social_url', '').strip()
    deptos_ids = request.form.getlist('departamento_ids')

    if not email_profissional or not whatsapp:
        flash("E-mail profissional e WhatsApp são obrigatórios para membros do staff.", "warning")
        return redirect(url_for('admin_sistema'))

    try:
        staff = CoreStaff.query.filter_by(usuario_id=usuario_alvo.id).first()

        if staff:
            # Atualização
            staff.email_profissional = email_profissional
            staff.whatsapp = whatsapp
            staff.cargo = cargo
            if hasattr(staff, 'rede_social_url'):
                staff.rede_social_url = rede_social_url

            flash(f"Perfil de Staff de '{usuario_alvo.username}' atualizado com sucesso!", "success")
        else:
            # Criação (Sem o argumento 'nome', pois o CoreStaff usa a relação com Usuario)
            import uuid
            staff = CoreStaff(
                usuario_id=usuario_alvo.id,
                usuario_uuid=str(uuid.uuid4()),
                email_profissional=email_profissional,
                whatsapp=whatsapp,
                cargo=cargo,
                ativo=True
            )
            if hasattr(staff, 'rede_social_url'):
                staff.rede_social_url = rede_social_url

            database.session.add(staff)
            flash(f"'{usuario_alvo.username}' agora é um membro oficial do Staff!", "success")

        database.session.flush()

        # Re-alocação dos Departamentos
        CoreStaffDepartamento.query.filter_by(staff_id=staff.id).delete()

        for depto_id in deptos_ids:
            if depto_id.isdigit():
                associacao = CoreStaffDepartamento(
                    staff_id=staff.id,
                    departamento_id=int(depto_id)
                )
                database.session.add(associacao)

        database.session.commit()

    except Exception as e:
        database.session.rollback()
        flash(f"Erro ao salvar dados do staff: {str(e)}", "danger")

    return redirect(url_for('admin_sistema'))


@current_app.route('/core/admin/departamentos/<int:depto_id>/alternar-status', methods=['POST'])
@login_required
@apenas_admin
def admin_alternar_status_departamento(depto_id):
    """Alterna o status ativo/inativo de um departamento."""
    try:
        depto = CoreDepartamento.query.get_or_404(depto_id)
        depto.ativo = not depto.ativo
        database.session.commit()

        status_txt = "ativado" if depto.ativo else "desativado"
        flash(f"Departamento '{depto.nome}' foi {status_txt}.", "success")
    except Exception as e:
        database.session.rollback()
        flash(f"Erro ao alterar status do departamento: {e}", "danger")

    return redirect(url_for('admin_sistema'))


import re
import time
from urllib.parse import quote, urlparse
import requests

_CACHE_TTL_SEGUNDOS = 60 * 60 * 6  # 6 horas
_CACHE_MAX_ITENS = 512
_VIDEO_CACHE: dict[str, tuple[float, dict | None]] = {}


def _cache_get(chave: str):
    item = _VIDEO_CACHE.get(chave)
    if not item:
        return False, None
    expira_em, valor = item
    if time.monotonic() > expira_em:
        _VIDEO_CACHE.pop(chave, None)
        return False, None
    return True, valor


def _cache_set(chave: str, valor: dict | None) -> None:
    if len(_VIDEO_CACHE) >= _CACHE_MAX_ITENS:
        # Remove os itens mais antigos para manter a memória controlada
        chaves_ordenadas = sorted(_VIDEO_CACHE.items(), key=lambda kv: kv[1][0])
        for k, _ in chaves_ordenadas[: len(_VIDEO_CACHE) // 4 + 1]:
            _VIDEO_CACHE.pop(k, None)
    _VIDEO_CACHE[chave] = (time.monotonic() + _CACHE_TTL_SEGUNDOS, valor)


def _extrair_id_youtube(url: str) -> str | None:
    padroes = [
        r"(?:youtube\.com/watch\?.*v=|youtube\.com/shorts/|youtube\.com/embed/|youtu\.be/)([A-Za-z0-9_-]{6,})",
    ]
    for padrao in padroes:
        m = re.search(padrao, url, re.IGNORECASE)
        if m:
            return m.group(1)
    return None


def _resolver_url_final(url: str) -> str:
    try:
        resp = requests.get(
            url,
            allow_redirects=True,
            timeout=4,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                )
            },
        )
        return resp.url or url
    except Exception:
        return url

def extrair_embed_video(texto_ou_url: str) -> dict | None:
    if not texto_ou_url:
        return None

    urls = re.findall(r"https?://[^\s<>'\"]+", texto_ou_url)
    for url in urls:
        url_limpa = url.rstrip(".,!?;:)")
        hit, cached = _cache_get(url_limpa)
        if hit:
            if cached:
                return dict(cached)
            continue

        parsed = urlparse(url_limpa)
        host = (parsed.netloc or "").lower()
        resultado: dict | None = None

        # 1. YouTube (watch, shorts, youtu.be, embed)
        if "youtube.com" in host or "youtu.be" in host:
            yt_id = _extrair_id_youtube(url_limpa)
            if yt_id:
                eh_shorts = "/shorts/" in url_limpa.lower()
                resultado = {
                    "plataforma": "youtube",
                    "orientacao": "vertical" if eh_shorts else "horizontal",
                    "embed_url": f"https://www.youtube.com/embed/{yt_id}",
                    "thumbnail_url": f"https://img.youtube.com/vi/{yt_id}/hqdefault.jpg",
                    "url_original": url_limpa,
                }

        if resultado:
            _cache_set(url_limpa, resultado)
            return dict(resultado)

        _cache_set(url_limpa, None)

    return None

def _pode_usar_youtube_na_postagem(usuario, local_obj):
    import unicodedata
    from sqlalchemy import or_
    from feedin.modules.auth.models import ModCadastroCliente

    # 1. Administrador da plataforma
    if getattr(usuario, 'nivel_acesso', None) == 9999:
        return True

    # 2. Administrador/proprietário de empresa exige empresa/local marcado
    if not local_obj:
        return False

    empresa_id_alvo = getattr(local_obj, 'empresa_id', None) or getattr(local_obj, 'id', None)
    if not empresa_id_alvo:
        return False

    def _norm(txt):
        if not txt:
            return ''
        return unicodedata.normalize('NFKD', str(txt)).encode('ascii', 'ignore').decode('ascii').strip().lower()

    # Localiza o modelo ColaboradorContrato conforme o módulo carregado
    colab_model = globals().get('ColaboradorContrato')
    if not colab_model:
        for mod_path in ('feedin.modules.empresa.models', 'feedin.modules.agenda.models', 'feedin.models'):
            try:
                mod = __import__(mod_path, fromlist=['ColaboradorContrato'])
                if hasattr(mod, 'ColaboradorContrato'):
                    colab_model = getattr(mod, 'ColaboradorContrato')
                    break
            except Exception:
                continue

    if not colab_model:
        return False

    # IDs de ModCadastroCliente vinculados a este Usuario
    ids_cadastro_cliente = [
        c.id for c in ModCadastroCliente.query.filter_by(usuario_id=usuario.id).all() if c.id
    ]

    filtros_usuario = [colab_model.id_usuario == usuario.id]
    if ids_cadastro_cliente:
        filtros_usuario.append(colab_model.id_cadastro_cliente.in_(ids_cadastro_cliente))

    contratos = colab_model.query.filter(
        colab_model.id_local == empresa_id_alvo,
        or_(*filtros_usuario)
    ).all()

    for contrato in contratos:
        if contrato.status_profissional and _norm(contrato.status_profissional) not in ('ativo', 'ativa'):
            continue
        if _norm(contrato.papel_nome) == 'proprietario':
            return True

    return False

from sqlalchemy import or_
from feedin.modules.auth.models import ModCadastroCliente
from feedin.modules.empresa.models import ColaboradorContrato


def obter_ids_locais_proprietario(usuario) -> list[int]:
    if not usuario or not getattr(usuario, "is_authenticated", False):
        return []

    clientes_ids = [
        c.id
        for c in ModCadastroCliente.query.filter_by(usuario_id=usuario.id).all()
        if c.id
    ]

    filtros_vinculo = [ColaboradorContrato.id_usuario == usuario.id]
    if clientes_ids:
        filtros_vinculo.append(ColaboradorContrato.id_cadastro_cliente.in_(clientes_ids))

    contratos = ColaboradorContrato.query.filter(or_(*filtros_vinculo)).all()

    ids_locais = set()
    for contrato in contratos:
        papel = (contrato.papel_nome or "").strip().lower()
        status = (contrato.status_profissional or "").strip().lower()

        if papel in ("proprietario", "proprietário") and (not status or status in ("ativo", "ativa")):
            if contrato.id_local is not None:
                ids_locais.add(int(contrato.id_local))

    return sorted(ids_locais)
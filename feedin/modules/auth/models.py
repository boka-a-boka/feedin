import uuid
from feedin import database as db
from datetime import datetime, timezone
from flask_wtf import FlaskForm
from wtforms import StringField, PasswordField, SubmitField
from wtforms.validators import DataRequired, Email, Length, EqualTo
from flask_login import UserMixin
import uuid
from datetime import datetime, timezone
from feedin import database as db
from flask import url_for
from feedin.utils import resolver_url_midia


class ModCadastroCliente(db.Model, UserMixin):
    """
    PERFIL DE CREDENCIAIS UNIFICADO: Tabela paralela de clientes comum a todos os módulos.
    Centraliza e-mail, metadados de balcão, gênero, estado civil, WhatsApp, CPF (criptografado/hash)
    e hash de senha para acesso seguro ao PWA.
    """
    __tablename__ = 'mod_cadastro_cliente'

    id = db.Column(db.String(36), primary_key=True, default=lambda: str(uuid.uuid4()))

    # Elo 1X1 Opcional com o FeedIn Core (Se for NULL, o cliente é só do balcão)
    usuario_id = db.Column(db.Integer, db.ForeignKey('usuario.id'), nullable=True)

    # Dados obrigatórios coletados no balcão/módulo
    nome = db.Column(db.String(150), nullable=False)
    email = db.Column(db.String(150), unique=True, nullable=False)

    # 🛡️ Mantido nullable=False: Casos sem telefone persistem como string vazia ('') tratada na rota
    whatsapp = db.Column(db.String(20), nullable=False)
    data_nascimento = db.Column(db.Date, nullable=True)

    # 🎯 DOMÍNIOS DE GÊNERO E ESTADO CIVIL NO MÓDULO (Chaves Estrangeiras Integer)
    genero = db.Column(db.Integer, db.ForeignKey('generos.id'), nullable=True)
    estado_civil = db.Column(db.Integer, db.ForeignKey('estadocivil.id'), nullable=True)

    # Relacionamentos para consulta rápida das descrições nas tabelas de domínio
    rel_genero = db.relationship('Generos', foreign_keys=[genero], lazy='select')
    rel_estado_civil = db.relationship('EstadoCivil', foreign_keys=[estado_civil], lazy='select')

    # Motores de Segurança e Conformidade do CPF
    cpf_hash = db.Column(db.String(64), index=True, unique=False)
    cpf_encrypted = db.Column(db.LargeBinary, nullable=False)

    # Credenciais de Acesso ao Módulo
    username_modulo = db.Column(db.String(50), unique=True, nullable=False)
    senha_hash = db.Column(db.String(255), nullable=False)

    # Controle de Estado e Auditoria
    status_conta = db.Column(db.String(20), default='ativo')  # ativo, suspenso, bloqueado_fraude
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    # Relacionamento direto com o Usuário para consultas no ecossistema
    usuario_core = db.relationship('Usuario', backref=db.backref('cadastros_modulos', lazy='dynamic'))

    @property
    def is_active(self):
        """O Flask-Login checa se a conta está ativa antes de efetivar o login."""
        return self.status_conta == 'ativo'

    def get_id(self):
        """Retorna a chave primária UUID (String 36) para o Flask-Login."""
        return str(self.id)

    @property
    def cpf(self):
        """Descriptografa o CPF sob demanda utilizando o Fernet do Core."""
        from flask import current_app
        return current_app.fernet.decrypt(self.cpf_encrypted).decode()

    @cpf.setter
    def cpf(self, plain_cpf):
        """Hashea e encripta o CPF usando os motores do Core."""
        from flask import current_app
        from feedin.models import IdentidadeCivil
        self.cpf_hash = IdentidadeCivil.gerar_hash(plain_cpf)
        self.cpf_encrypted = current_app.fernet.encrypt(plain_cpf.encode())

    def __repr__(self):
        return f"<ModCadastroCliente {self.nome} ({self.username_modulo})>"

    @property
    def nome_completo(self):
        if self.usuario_core and self.usuario_core.identidade:
            return self.usuario_core.identidade.nome_completo_oficial
        return self.nome


class ModFilaAtivacaoCliente(db.Model):
    """
    Tabela de trânsito (O Limbo). Guarda os pré-cadastros realizados no balcão
    ou via fluxo avulso aguardando ativação/definição de senha pelo cliente.
    """
    __tablename__ = 'mod_fila_ativacao_cliente'

    id = db.Column(db.Integer, primary_key=True)
    usuario_id = db.Column(db.Integer, db.ForeignKey('usuario.id'), nullable=True)
    agendamento_id = db.Column(
        db.Integer,
        db.ForeignKey('agh_agendamento.id', ondelete='SET NULL'),
        nullable=True,
        index=True
    )

    # Ponto vital para consulta, autopreenchimento e unificação pós-ativação
    cpf_hash = db.Column(db.String(64), index=True, nullable=True)
    qtd_agendamentos_avulsos = db.Column(db.Integer, default=1, nullable=False)
    ultimo_agendamento_avulso_em = db.Column(db.DateTime, nullable=True)

    nome = db.Column(db.String(100), nullable=False)
    whatsapp = db.Column(db.String(20), nullable=False)
    email = db.Column(db.String(255), nullable=True)

    data_disparo = db.Column(db.DateTime, nullable=True)
    data_expiracao = db.Column(db.DateTime, nullable=False)
    data_tentativa_abertura = db.Column(db.DateTime, nullable=True)


class FormLoginModulo(FlaskForm):
    email = StringField('E-mail de Acesso', validators=[DataRequired(), Email()])
    senha = PasswordField('Senha', validators=[DataRequired(), Length(min=6)])
    botao_confirmacao = SubmitField('Acessar Plataforma')

class FormHabilitarModulo(FlaskForm):
    nome = StringField('Nome Completo Oficial', validators=[DataRequired()])
    email = StringField('E-mail de Acesso', validators=[DataRequired(), Email()])
    whatsapp = StringField('WhatsApp / Celular', validators=[DataRequired()])
    cpf = StringField('CPF (Apenas números)', validators=[DataRequired(), Length(min=11, max=14)])
    senha = PasswordField('Crie uma Senha', validators=[DataRequired(), Length(min=6)])
    confirmar_senha = PasswordField('Confirme a Senha', validators=[DataRequired(), EqualTo('senha', message='As senhas devem ser idênticas.')])
    botao_confirmacao = SubmitField('Habilitar meu Acesso')


class VinculoUsuarioEmpresa(db.Model):
    __tablename__ = 'vinculos_usuario_empresa'

    id = db.Column(db.Integer, primary_key=True)

    # Elos lógicos
    usuario_id = db.Column(db.Integer, db.ForeignKey('usuario.id'), nullable=False)
    empresa_id = db.Column(db.Integer, db.ForeignKey('ese_empresa.id'), nullable=False)

    # Mapeamento do userpaper
    papel_nome = db.Column(db.String(30), nullable=False)  # Ex: 'gerente', 'supervisor', 'caixa'
    papel_nivel = db.Column(db.Integer, nullable=False)  # Ex: 777, 666, 500 (O peso numérico)

    # Rastreabilidade do vínculo
    data_vinculo = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    ativo = db.Column(db.Boolean, default=True)

    # Relacionamentos para facilitar buscas
    usuario = db.relationship('Usuario', backref=db.backref('vinculos_empresas', lazy=True))
    empresa = db.relationship('EseEmpresa', backref=db.backref('equipe_vinculada', lazy=True))

    def __repr__(self):
        return f"<Vinculo: Usuário ID {self.usuario_id} é {self.papel_nome} ({self.papel_nivel}) na Empresa ID {self.empresa_id}>"

class ModVinculoModulo(db.Model):
    """
    TABELA RELACIONAL: Mapeia de forma universal o acesso do cliente a múltiplos
    módulos externos (agenda, convites, cardapio, etc.) unificados pelo CPF.
    """
    __tablename__ = 'mod_vinculo_modulo'
    __table_args__ = {'extend_existing': True}

    id = db.Column(db.Integer, primary_key=True)

    # O elo universal de ligação (Hash do CPF vindo da varredura)
    cpf_hash = db.Column(db.String(64), index=True, nullable=False)

    # Identificador do módulo (ex: 'agenda', 'venda_convites', 'cardapio_online')
    modulo_slug = db.Column(db.String(50), nullable=False)

    # Contexto local (Vincula o usuário à barbearia, restaurante ou estabelecimento atual)
    local_id = db.Column(db.Integer, db.ForeignKey('locais.id'), nullable=True)

    # Flexibilidade: Caso o usuário queira usar um e-mail de notificação diferente para ESTE módulo
    email_customizado = db.Column(db.String(255), nullable=True)

    # 📌 NOVO CAMPO: Foto de perfil específica deste vínculo/módulo
    foto_url = db.Column(db.String(255), nullable=True)

    # Metadados operacionais
    criado_em = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    ativo = db.Column(db.Boolean, default=True)

    @classmethod
    def obter_vinculo_cliente(cls, modulo_slug: str, cpf_hash: str, email: str):
        """
        Busca o vínculo ativo do cliente exigindo obrigatoriamente a combinação
        exata dos 3 parâmetros (Módulo E CPF Hash E E-mail).
        """
        # Se qualquer um dos parâmetros obrigatórios for ausente, interrompe a busca
        if not modulo_slug or not cpf_hash or not email:
            return None

        # Filtro E (AND) estrito para os 3 critérios
        return cls.query.filter(
            cls.modulo_slug == modulo_slug,
            cls.cpf_hash == cpf_hash,
            cls.email_customizado == email
        ).first()

    @property
    def url_foto_perfil(self) -> str:
        """Resolve a URL pública da foto deste vínculo de módulo."""
        return resolver_url_midia(
            caminho_arquivo=self.foto_url,
            modulo=self.modulo_slug or 'core',
            fallback_filename=None
        )

    def __repr__(self):
        return f"<ModVinculoModulo CPF_Hash: {self.cpf_hash[:8]} -> Módulo: {self.modulo_slug}>"


# TABELA DE VÍNCULO DE INTERESSES DOS MÓDULOS (BALCÃO / PWA)
mod_cliente_interesses = db.Table('mod_cliente_interesses',
    db.Column('mod_cliente_id', db.String(36), db.ForeignKey('mod_cadastro_cliente.id', ondelete='CASCADE'), primary_key=True),
    db.Column('taxonomia_id', db.Integer, db.ForeignKey('taxonomia.id', ondelete='CASCADE'), primary_key=True),
    db.Column('origem_consumo', db.String(30), default='balcao'), # 'balcao', 'pwa', 'agendamento'
    db.Column('criado_em', db.DateTime, default=lambda: datetime.now(timezone.utc)),
    extend_existing=True
)


class AthAtribContexto(db.Model):
    """
    A TABELA DE MEMÓRIA URBANA E SOCIAL (NOVA).

    UTILIDADE TÉCNICA E NEGÓCIO:
    Armazena de forma elástica as respostas de enquetes e os metadados de
    relacionamento que os módulos (como a Agenda) capturam, mas quem gerencia
    é o Auth.

    Permite saber, por exemplo, desde que ano o usuário frequenta um local,
    como conheceu o estabelecimento, etc., personalizando o atendimento de balcão.
    """
    __tablename__ = 'ath_atrib_contexto'

    id = db.Column(db.Integer, primary_key=True)

    # Elo com a tabela principal herdada do seu legado
    cadastro_cliente_id = db.Column(db.String(36), db.ForeignKey('mod_cadastro_cliente.id'), nullable=False)

    # ID do estabelecimento (Local) onde a informação faz sentido
    local_id = db.Column(db.Integer, db.ForeignKey('locais.id'), nullable=True)

    # A chave e o valor do atributo coletado
    chave = db.Column(db.String(50), nullable=False, index=True)  # Ex: 'ano_inicio_relacionamento'
    valor = db.Column(db.TEXT, nullable=False)  # Ex: '2021'

    criado_em = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    # Relacionamento direto para consultas fáceis
    cliente = db.relationship('ModCadastroCliente', backref=db.backref('atributos_contexto', lazy='dynamic'))

    # Restrição para garantir consistência (uma resposta por pergunta, por cliente, por local)
    __table_args__ = (
        db.UniqueConstraint('cadastro_cliente_id', 'local_id', 'chave', name='uq_cliente_local_chave'),
    )

    def __repr__(self):
        return f"<AthAtribContexto Cliente: {self.cadastro_cliente_id[:8]} - {self.chave}: {self.valor}>"
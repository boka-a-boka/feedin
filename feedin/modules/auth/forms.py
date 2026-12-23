from flask_wtf import FlaskForm
from wtforms import StringField, PasswordField, SubmitField, BooleanField
from wtforms.validators import DataRequired, Email, Length, EqualTo, Regexp


class FormLoginUniversal(FlaskForm):
    """
    O formulário canônico de entrada do ecossistema FeedIn.
    """
    email = StringField('E-mail', validators=[
        DataRequired(message="O e-mail é obrigatório para acessar sua conta."),
        Regexp(r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$', message="Insira um e-mail válido.")
    ])

    senha = PasswordField('Senha', validators=[
        DataRequired(message="A senha é obrigatória.")
    ])

    lembrar_me = BooleanField('Lembrar-me')

    botao_confirmacao = SubmitField('Acessar plataforma')

class RecuperarSenhaForm(FlaskForm):
    email = StringField(
        'E-mail',
        validators=[
            DataRequired(message='Informe seu e-mail cadastrado.'),
            Email(message='Informe um e-mail válido.'),
            Length(max=150),
        ],
    )
    botao_confirmacao = SubmitField('Enviar link de recuperação')


class RedefinirSenhaForm(FlaskForm):
    nova_senha = PasswordField(
        'Nova senha',
        validators=[
            DataRequired(message='Informe a nova senha.'),
            Length(min=6, max=128, message='A nova senha deve ter entre 6 e 128 caracteres.'),
        ],
    )
    confirma_senha = PasswordField(
        'Confirmar nova senha',
        validators=[
            DataRequired(message='Confirme a nova senha.'),
            EqualTo('nova_senha', message='As senhas não coincidem.'),
        ],
    )
    botao_confirmacao = SubmitField('Salvar nova senha')
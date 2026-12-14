# main.py
import re
from urllib.parse import urlparse, parse_qs
from flask import render_template
from feedin import create_app, database


def extrair_embed_video(texto: str):
    if not texto:
        return None

    urls = re.findall(r'https?://[^\s<>"\']+', texto)
    for raw_url in urls:
        url_limpa = raw_url.rstrip('.,);!?]')
        try:
            parsed = urlparse(url_limpa)
        except Exception:
            continue

        host = (parsed.netloc or '').lower().lstrip('www.')
        path = parsed.path or ''

        # 1. YouTube (watch, youtu.be, shorts, embed)
        video_id = None
        if host == 'youtu.be':
            partes = [p for p in path.split('/') if p]
            if partes:
                video_id = partes[0]
        elif host in ('youtube.com', 'm.youtube.com', 'music.youtube.com'):
            if path == '/watch':
                video_id = parse_qs(parsed.query).get('v', [None])[0]
            elif path.startswith('/shorts/') or path.startswith('/embed/'):
                partes = [p for p in path.split('/') if p]
                if len(partes) >= 2:
                    video_id = partes[1]

        if video_id and re.fullmatch(r'[A-Za-z0-9_-]{6,20}', video_id):
            return {
                'plataforma': 'youtube',
                'embed_url': f'https://www.youtube-nocookie.com/embed/{video_id}',
                'url_original': url_limpa,
            }

        # 2. TikTok (links com /video/<id>)
        if host in ('tiktok.com', 'm.tiktok.com'):
            match = re.search(r'/video/(\d+)', path)
            if match:
                tt_id = match.group(1)
                return {
                    'plataforma': 'tiktok',
                    'embed_url': f'https://www.tiktok.com/embed/v2/{tt_id}',
                    'url_original': url_limpa,
                }

    return None


# Solicita a construção de uma instância limpa do aplicativo
app = create_app()

app.jinja_env.cache = {}  # Desativa o cache do Jinja em ambiente de desenvolvimento
app.jinja_env.globals["extrair_embed_video"] = extrair_embed_video


@app.route("/agenda-pro")
@app.route("/campanha")
def campanha_agenda_pro():
    total_agenda_ativas = 0
    try:
        from feedin.modules.empresa.models import ModEmpresaModulo

        total_agenda_ativas = (
            ModEmpresaModulo.query.filter_by(
                modulo_slug="agenda",
                ativo=True,
            ).count()
        )
    except Exception:
        total_agenda_ativas = 0

    limite_lote_1 = 20
    vagas_restantes_lote_1 = max(0, limite_lote_1 - total_agenda_ativas)

    return render_template(
        "campanha/agenda_pro.html",
        total_agenda_ativas=total_agenda_ativas,
        limite_lote_1=limite_lote_1,
        vagas_restantes_lote_1=vagas_restantes_lote_1,
    )


with app.app_context():
    database.create_all()
    print("Banco de dados verificado com sucesso!")

if __name__ == "__main__":
    # use_reloader=False mantido conforme sua configuração de debug atual
    app.run(debug=False, use_reloader=False, port=8000)
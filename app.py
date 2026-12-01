"""Servidor de cadastro da Sala VIP -> facial Intelbras.

Fluxo: QR code na porta -> /cadastro (celular, tira selfie) -> servidor grava ->
(aprovação automática ou manual em /admin) -> envia usuário + face ao facial ->
a pessoa olha para o facial e a porta abre.
"""
import io
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from functools import wraps

import qrcode
from flask import Flask, Response, g, jsonify, redirect, render_template, request, url_for
from PIL import Image, ImageOps

from intelbras import IntelbrasError, IntelbrasFacial

# ---------------- configuração (variáveis de ambiente / .env) ----------------
def env(k, d=None):
    return os.environ.get(k, d)


def load_dotenv(path=".env"):
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                v = v.split(" #", 1)[0].strip()  # permite comentário no fim da linha
                os.environ.setdefault(k.strip(), v)


load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

FACIAL_HOST = env("FACIAL_HOST", "192.168.1.201")
FACIAL_USER = env("FACIAL_USER", "admin")
FACIAL_PASS = env("FACIAL_PASS", "")
FACIAL_PORTA = int(env("FACIAL_PORTA", "1"))
PUBLIC_URL = env("PUBLIC_URL", "http://localhost:8080").rstrip("/")
ADMIN_PASS = env("ADMIN_PASS", "trocar-esta-senha")
AUTO_APROVAR = env("AUTO_APROVAR", "1") == "1"  # padrão: tudo automático, sem recepção
VALIDADE_HORAS = int(env("VALIDADE_HORAS", "0"))  # 0 = vitalício (padrão)
NOME_LOCAL = env("NOME_LOCAL", "Sala VIP")
DB_PATH = env("DB_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "salavip.db"))
FOTOS_DIR = env("FOTOS_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "fotos"))
ID_BASE = int(env("ID_BASE", "90000"))  # IDs no facial: 90001, 90002... (não colide com outros cadastros)

os.makedirs(FOTOS_DIR, exist_ok=True)
facial = IntelbrasFacial(FACIAL_HOST, FACIAL_USER, FACIAL_PASS, FACIAL_PORTA)
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 15 * 1024 * 1024


# ---------------- banco ----------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS cadastros (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  nome TEXT NOT NULL,
  telefone TEXT,
  documento TEXT,
  status TEXT NOT NULL DEFAULT 'pendente', -- pendente | ativo | recusado | expirado | erro | revogado | substituido
  valido_de TEXT,
  valido_ate TEXT,
  erro TEXT,
  criado_em TEXT NOT NULL,
  atualizado_em TEXT NOT NULL
);
"""


def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(_):
    d = g.pop("db", None)
    if d:
        d.close()


with sqlite3.connect(DB_PATH) as c:
    c.executescript(SCHEMA)


def agora():
    return datetime.now().replace(microsecond=0)


def facial_id(cad_id):
    return ID_BASE + int(cad_id)


def foto_path(cad_id):
    return os.path.join(FOTOS_DIR, f"{cad_id}.jpg")


# ---------------- foto ----------------
def preparar_foto(raw: bytes) -> bytes:
    """Normaliza a selfie para o padrão aceito pelo facial: JPEG, retrato, <= 100 KB."""
    img = Image.open(io.BytesIO(raw))
    img = ImageOps.exif_transpose(img).convert("RGB")
    w, h = img.size
    if w < 150 or h < 150:
        raise ValueError("Foto muito pequena")
    # recorta para proporção 3:4 (retrato) centralizado
    alvo = 3 / 4
    if w / h > alvo:
        nw = int(h * alvo)
        img = img.crop(((w - nw) // 2, 0, (w - nw) // 2 + nw, h))
    else:
        nh = int(w / alvo)
        img = img.crop((0, (h - nh) // 2, w, (h - nh) // 2 + nh))
    img.thumbnail((480, 640))
    for q in (90, 80, 70, 60, 50, 40):
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=q)
        if buf.tell() <= 100 * 1024:
            return buf.getvalue()
    return buf.getvalue()


# ---------------- envio ao facial ----------------
def ativar(cad_id):
    row = db().execute("SELECT * FROM cadastros WHERE id=?", (cad_id,)).fetchone()
    inicio = agora()
    fim = inicio + timedelta(hours=VALIDADE_HORAS) if VALIDADE_HORAS > 0 else datetime(2037, 12, 31, 23, 59, 59)
    try:
        with open(foto_path(cad_id), "rb") as f:
            jpeg = f.read()
        # ValidFrom 1 dia antes: a VPS fica em UTC e o facial no horário de Brasília (3h atrás);
        # com "agora" o acesso só valeria daqui a 3h e o facial mostraria "acesso negado"
        facial.enroll(facial_id(cad_id), row["nome"], jpeg, inicio - timedelta(days=1), fim)
        db().execute(
            "UPDATE cadastros SET status='ativo', valido_de=?, valido_ate=?, erro=NULL, atualizado_em=? WHERE id=?",
            (inicio.isoformat(), fim.isoformat(), agora().isoformat(), cad_id),
        )
        ok = True
    except (IntelbrasError, OSError) as e:
        db().execute(
            "UPDATE cadastros SET status='erro', erro=?, atualizado_em=? WHERE id=?",
            (str(e), agora().isoformat(), cad_id),
        )
        ok = False
    db().commit()
    return ok


def remover(cad_id, novo_status):
    try:
        facial.remove_user(facial_id(cad_id))
        erro = None
    except IntelbrasError as e:
        erro = str(e)
    db().execute(
        "UPDATE cadastros SET status=?, erro=?, atualizado_em=? WHERE id=?",
        (novo_status, erro, agora().isoformat(), cad_id),
    )
    db().commit()


def manutencao():
    """Roda sozinho a cada minuto, sem ninguém olhando:
    - reenvia ao facial os cadastros que falharam (facial desligado, rede caiu...)
    - tira do facial quem passou da validade (o facial já bloqueia pelo ValidTo;
      isto só mantém a memória do aparelho limpa)."""
    while True:
        try:
            with app.app_context():
                limite = (agora() - timedelta(hours=max(VALIDADE_HORAS, 24))).isoformat()
                for r in db().execute(
                    "SELECT id FROM cadastros WHERE status='erro' AND criado_em > ?", (limite,)
                ).fetchall():
                    ativar(r["id"])
                for r in db().execute(
                    "SELECT id FROM cadastros WHERE status='ativo' AND valido_ate < ?",
                    (agora().isoformat(),),
                ).fetchall():
                    remover(r["id"], "expirado")
        except Exception as e:  # nunca derrubar a thread
            app.logger.warning("manutencao: %s", e)
        time.sleep(60)


def substituir_anteriores(cad_id, telefone, documento):
    """Se a mesma pessoa (mesmo celular ou CPF) se cadastrar de novo, a foto nova
    substitui a antiga no facial em vez de ocupar outra vaga."""
    if not telefone and not documento:
        return
    rows = db().execute(
        "SELECT id FROM cadastros WHERE id<>? AND status IN ('ativo','erro') AND "
        "((telefone<>'' AND telefone=?) OR (documento<>'' AND documento=?))",
        (cad_id, telefone, documento),
    ).fetchall()
    for r in rows:
        remover(r["id"], "substituido")


# ---------------- público ----------------
@app.get("/")
def home():
    return redirect(url_for("cadastro"))


LOGO_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


def logo_arquivo():
    for ext in ("svg", "png", "jpg", "jpeg", "webp"):
        p = os.path.join(LOGO_DIR, "logo." + ext)
        if os.path.exists(p):
            return p
    return None


@app.get("/logo")
def logo():
    p = logo_arquivo()
    if not p:
        return Response(status=404)
    tipos = {"svg": "image/svg+xml", "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp"}
    with open(p, "rb") as f:
        return Response(f.read(), mimetype=tipos[p.rsplit(".", 1)[1]], headers={"Cache-Control": "max-age=3600"})


@app.get("/cadastro")
def cadastro():
    return render_template("cadastro.html", local=NOME_LOCAL, tem_logo=bool(logo_arquivo()))


@app.post("/api/cadastro")
def api_cadastro():
    nome = (request.form.get("nome") or "").strip()
    telefone = (request.form.get("telefone") or "").strip()
    documento = (request.form.get("documento") or "").strip()
    consentimento = request.form.get("consentimento") == "1"
    foto = request.files.get("foto")
    if len(nome) < 3:
        return jsonify(ok=False, erro="Informe seu nome completo."), 400
    if not consentimento:
        return jsonify(ok=False, erro="É preciso aceitar o uso da imagem para o acesso."), 400
    if not foto:
        return jsonify(ok=False, erro="Tire uma foto do seu rosto."), 400
    try:
        jpeg = preparar_foto(foto.read())
    except Exception:
        return jsonify(ok=False, erro="Não foi possível ler a foto. Tente de novo."), 400

    ts = agora().isoformat()
    cur = db().execute(
        "INSERT INTO cadastros (nome, telefone, documento, criado_em, atualizado_em) VALUES (?,?,?,?,?)",
        (nome, telefone, documento, ts, ts),
    )
    cad_id = cur.lastrowid
    db().commit()
    with open(foto_path(cad_id), "wb") as f:
        f.write(jpeg)

    if AUTO_APROVAR:
        substituir_anteriores(cad_id, telefone, documento)
        if ativar(cad_id):
            return jsonify(ok=True, id=cad_id, status="ativo", msg="Pronto! Olhe para o leitor facial da porta para entrar.")
        return jsonify(ok=True, id=cad_id, status="erro",
                       msg="Cadastro recebido! Estamos enviando para o leitor, aguarde um instante nesta tela.")
    return jsonify(ok=True, id=cad_id, status="pendente", msg="Cadastro enviado! Aguarde a liberação.")


@app.get("/api/cadastro/<int:cad_id>/status")
def api_status(cad_id):
    row = db().execute("SELECT status FROM cadastros WHERE id=?", (cad_id,)).fetchone()
    return jsonify(status=row["status"] if row else "inexistente")


# ---------------- admin ----------------
def admin_required(fn):
    @wraps(fn)
    def wrap(*a, **kw):
        auth = request.authorization
        if not auth or auth.password != ADMIN_PASS:
            return Response("Login necessário", 401, {"WWW-Authenticate": 'Basic realm="Sala VIP"'})
        return fn(*a, **kw)

    return wrap


@app.get("/admin")
@admin_required
def admin():
    rows = db().execute("SELECT * FROM cadastros ORDER BY id DESC LIMIT 300").fetchall()
    return render_template(
        "admin.html", rows=rows, local=NOME_LOCAL, auto=AUTO_APROVAR, validade=VALIDADE_HORAS, facial_host=FACIAL_HOST, tem_logo=bool(logo_arquivo())
    )


@app.get("/admin/foto/<int:cad_id>")
@admin_required
def admin_foto(cad_id):
    with open(foto_path(cad_id), "rb") as f:
        return Response(f.read(), mimetype="image/jpeg")


@app.post("/admin/<int:cad_id>/<acao>")
@admin_required
def admin_acao(cad_id, acao):
    if acao in ("aprovar", "reenviar"):
        ativar(cad_id)
    elif acao == "recusar":
        db().execute("UPDATE cadastros SET status='recusado', atualizado_em=? WHERE id=?", (agora().isoformat(), cad_id))
        db().commit()
    elif acao == "revogar":
        remover(cad_id, "revogado")
    return redirect(url_for("admin"))


@app.post("/admin/abrir-porta")
@admin_required
def admin_abrir():
    try:
        facial.open_door()
    except IntelbrasError as e:
        return Response(f"Erro: {e}", 502)
    return redirect(url_for("admin"))


@app.get("/admin/testar-facial")
@admin_required
def admin_testar():
    try:
        return jsonify(ok=True, info=facial.info())
    except IntelbrasError as e:
        return jsonify(ok=False, erro=str(e)), 502


@app.get("/admin/qrcode")
@admin_required
def admin_qrcode():
    return render_template("qrcode.html", url=PUBLIC_URL + "/cadastro", local=NOME_LOCAL, tem_logo=bool(logo_arquivo()))


@app.get("/admin/qrcode.png")
@admin_required
def admin_qrcode_png():
    img = qrcode.make(PUBLIC_URL + "/cadastro", box_size=12, border=2)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return Response(buf.getvalue(), mimetype="image/png")


threading.Thread(target=manutencao, daemon=True).start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(env("PORT", "8080")))

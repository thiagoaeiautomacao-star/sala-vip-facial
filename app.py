"""Servidor de cadastro da Sala VIP -> facial Intelbras.

Fluxo: QR code na porta -> /cadastro (celular, tira selfie) -> servidor grava ->
(aprovação automática ou manual em /admin) -> envia usuário + face ao facial ->
a pessoa olha para o facial e a porta abre.
"""
import csv
import io
import zipfile
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from functools import wraps
from zoneinfo import ZoneInfo

import requests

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
TELEGRAM_TOKEN = env("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = env("TELEGRAM_CHAT_ID", "")
TELEGRAM_CADASTROS = env("TELEGRAM_CADASTROS", "1") == "1"  # avisa cada cadastro novo (com a selfie)
TELEGRAM_NEGADOS = env("TELEGRAM_NEGADOS", "0") == "1"  # avisa também tentativas negadas
BACKUP_HORA = int(env("BACKUP_HORA", "23"))  # hora (Brasília) do backup diário no Telegram; -1 desliga
FUSO = ZoneInfo(env("FUSO", "America/Sao_Paulo"))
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
CREATE TABLE IF NOT EXISTS entradas (
  rec_no INTEGER PRIMARY KEY,       -- número do registro no facial
  epoch INTEGER NOT NULL,           -- CreateTime do facial
  quando TEXT NOT NULL,             -- data/hora local (America/Sao_Paulo)
  user_id TEXT,
  nome TEXT,
  cad_id INTEGER,                   -- cadastro da Sala VIP (se for um ID 90001+)
  liberado INTEGER NOT NULL,        -- 1 = entrou, 0 = negado
  metodo TEXT,
  bruto TEXT
);
CREATE INDEX IF NOT EXISTS entradas_epoch ON entradas(epoch);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS aberturas (  -- quem clicou em "Abrir porta" no painel
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  epoch INTEGER NOT NULL,
  quem TEXT,
  ip TEXT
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
                limite = (agora() - timedelta(days=30)).isoformat()  # facial fora do ar por até 30 dias: reenvia sozinho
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


# ---------------- Telegram ----------------
def telegram(texto, foto=None):
    """Manda mensagem (e foto opcional) para o grupo/conversa do Telegram. Nunca levanta erro."""
    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT_ID):
        return False
    base = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"
    try:
        if foto:
            r = requests.post(f"{base}/sendPhoto", data={"chat_id": TELEGRAM_CHAT_ID, "caption": texto},
                              files={"photo": ("foto.jpg", foto, "image/jpeg")}, timeout=20)
        else:
            r = requests.post(f"{base}/sendMessage", data={"chat_id": TELEGRAM_CHAT_ID, "text": texto}, timeout=20)
        if not r.ok:
            app.logger.warning("telegram: %s %s", r.status_code, r.text[:200])
        return r.ok
    except requests.RequestException as e:
        app.logger.warning("telegram: %s", e)
        return False


def ler_foto(cad_id):
    try:
        with open(foto_path(cad_id), "rb") as f:
            return f.read()
    except OSError:
        return None


# ---------------- registro de entradas (backup de quem entrou) ----------------
METODOS = {"15": "rosto", "1": "cartão", "0": "senha", "4": "digital", "21": "QR code", "41": "abertura remota"}


def coletar_entradas():
    """Busca no facial os registros novos de acesso, grava no banco e avisa no Telegram.
    Na primeira vez só grava (não manda o histórico antigo para o Telegram)."""
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        ultimo = con.execute("SELECT MAX(epoch) FROM entradas").fetchone()[0]
        primeira_vez = con.execute("SELECT 1 FROM meta WHERE k='coletor_ok'").fetchone() is None
        inicio = (ultimo or int(time.time()) - 86400) - 4 * 3600  # folga p/ diferença de fuso do aparelho
        fim = int(time.time()) + 86400
        novos = []
        for r in facial.access_records(inicio, fim):
            try:
                rec_no = int(r.get("RecNo", ""))
                epoch = int(float(r.get("CreateTime", "0")))
            except ValueError:
                continue
            if con.execute("SELECT 1 FROM entradas WHERE rec_no=?", (rec_no,)).fetchone():
                continue
            uid = r.get("UserID", "") or ""
            cad_id = int(uid) - ID_BASE if uid.isdigit() and int(uid) > ID_BASE else None
            nome = r.get("CardName", "") or ""
            if cad_id:
                c = con.execute("SELECT nome FROM cadastros WHERE id=?", (cad_id,)).fetchone()
                nome = c["nome"] if c else nome
            quando = datetime.fromtimestamp(epoch, FUSO).strftime("%Y-%m-%d %H:%M:%S")
            liberado = 1 if r.get("Status") == "1" else 0
            pelo_painel = False
            if liberado and not uid:
                a = con.execute(
                    "SELECT quem FROM aberturas WHERE ABS(epoch - ?) <= 120 ORDER BY ABS(epoch - ?) LIMIT 1",
                    (epoch, epoch),
                ).fetchone()
                if a:
                    nome, pelo_painel = f"{a['quem']} (pelo painel)", True
            con.execute(
                "INSERT INTO entradas (rec_no, epoch, quando, user_id, nome, cad_id, liberado, metodo, bruto) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (rec_no, epoch, quando, uid, nome, cad_id, liberado, METODOS.get(r.get("Method", ""), r.get("Method", "")),
                 repr(r)[:1000]),
            )
            if not pelo_painel:  # aberturas pelo painel já foram avisadas na hora do clique
                novos.append((quando, uid, nome, cad_id, liberado))
        con.execute("INSERT OR IGNORE INTO meta (k, v) VALUES ('coletor_ok', ?)", (agora().isoformat(),))
        con.commit()
        if primeira_vez:
            return
        for quando, uid, nome, cad_id, liberado in novos:
            hora = quando[8:10] + "/" + quando[5:7] + " " + quando[11:16]
            if liberado and not uid:
                telegram(f"🔓 Porta aberta sem rosto na {NOME_LOCAL} (remoto, app ou botão)\n🕒 {hora}")
            elif liberado:
                tel = ""
                if cad_id:
                    c = con.execute("SELECT telefone FROM cadastros WHERE id=?", (cad_id,)).fetchone()
                    tel = f"\n📱 {c['telefone']}" if c and c["telefone"] else ""
                telegram(f"✅ Entrou na {NOME_LOCAL}\n👤 {nome or 'ID ' + uid}{tel}\n🕒 {hora}",
                         ler_foto(cad_id) if cad_id else None)
            elif TELEGRAM_NEGADOS:
                telegram(f"⛔ Acesso negado na {NOME_LOCAL}\n👤 {nome or 'rosto não reconhecido'}\n🕒 {hora}")
    finally:
        con.close()


# ---------------- backup diário no Telegram ----------------
def montar_backup():
    """ZIP com cópia consistente do banco, planilhas de cadastros e entradas e as selfies
    (as fotos só entram se o arquivo couber no limite de 50 MB do Telegram)."""
    buf = io.BytesIO()
    copia = DB_PATH + ".backup"
    src, dst = sqlite3.connect(DB_PATH), sqlite3.connect(copia)
    src.backup(dst)
    src.close(); dst.close()
    con = sqlite3.connect(copia)
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(copia, "salavip.db")
        for tabela, nome in (("cadastros", "cadastros.csv"), ("entradas", "entradas.csv")):
            cur = con.execute(f"SELECT * FROM {tabela}")
            t = io.StringIO()
            w = csv.writer(t, delimiter=";")
            w.writerow([d[0] for d in cur.description])
            w.writerows(cur.fetchall())
            z.writestr(nome, "\ufeff" + t.getvalue())
        total = sum(os.path.getsize(os.path.join(FOTOS_DIR, f)) for f in os.listdir(FOTOS_DIR))
        fotos = total < 40 * 1024 * 1024
        if fotos:
            for f in sorted(os.listdir(FOTOS_DIR)):
                z.write(os.path.join(FOTOS_DIR, f), "fotos/" + f)
    n_cad = con.execute("SELECT COUNT(*) FROM cadastros WHERE status='ativo'").fetchone()[0]
    n_ent = con.execute("SELECT COUNT(*) FROM entradas WHERE liberado=1 AND quando >= date('now','-1 day')").fetchone()[0]
    con.close()
    os.remove(copia)
    return buf.getvalue(), n_cad, n_ent, fotos


def enviar_backup():
    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT_ID):
        return False
    dados, n_cad, n_ent, fotos = montar_backup()
    dia = datetime.now(FUSO).strftime("%Y-%m-%d")
    legenda = (f"💾 Backup {NOME_LOCAL} {dia}\n{n_cad} cadastros ativos · {n_ent} entradas nas últimas 24 h"
               + ("" if fotos else "\n(fotos não incluídas: passaram de 40 MB)"))
    try:
        r = requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendDocument",
                          data={"chat_id": TELEGRAM_CHAT_ID, "caption": legenda},
                          files={"document": (f"backup-salavip-{dia}.zip", dados, "application/zip")}, timeout=120)
        return r.ok
    except requests.RequestException as e:
        app.logger.warning("backup telegram: %s", e)
        return False


def agendador_backup():
    while True:
        try:
            agora_local = datetime.now(FUSO)
            dia = agora_local.strftime("%Y-%m-%d")
            if BACKUP_HORA >= 0 and agora_local.hour == BACKUP_HORA:
                con = sqlite3.connect(DB_PATH)
                feito = con.execute("SELECT v FROM meta WHERE k='backup_dia'").fetchone()
                if not feito or feito[0] != dia:
                    if enviar_backup():
                        con.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('backup_dia', ?)", (dia,))
                        con.commit()
                con.close()
        except Exception as e:
            app.logger.warning("backup: %s", e)
        time.sleep(300)


def coletor():
    while True:
        try:
            coletar_entradas()
        except Exception as e:  # facial fora do ar etc.: tenta de novo depois
            app.logger.warning("coletor de entradas: %s", e)
        time.sleep(20)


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
            if TELEGRAM_CADASTROS:
                threading.Thread(
                    target=telegram,
                    args=(f"🆕 Novo cadastro na {NOME_LOCAL}\n👤 {nome}\n📱 {telefone or '-'}"
                          + (f"\n🪪 {documento}" if documento else ""), jpeg),
                    daemon=True,
                ).start()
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


@app.get("/admin/abrir-porta")
@app.get("/admin/backup-agora")
@app.get("/admin/telegram-teste")
@admin_required
def admin_get_acao():
    # aberto pela barra de endereço / aba restaurada: não executa nada, volta para o painel
    return redirect(url_for("admin"))


@app.post("/admin/abrir-porta")
@admin_required
def admin_abrir():
    quem = (request.authorization.username or "").strip() or "sem nome"
    try:
        facial.open_door()
    except IntelbrasError as e:
        return Response(f"Erro: {e}", 502)
    db().execute("INSERT INTO aberturas (epoch, quem, ip) VALUES (?,?,?)",
                 (int(time.time()), quem, request.headers.get("X-Forwarded-For", request.remote_addr)))
    db().commit()
    hora = datetime.now(FUSO).strftime("%d/%m %H:%M")
    threading.Thread(target=telegram, args=(f"🔓 {quem} abriu a porta pelo painel da {NOME_LOCAL}\n🕒 {hora}",),
                     daemon=True).start()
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


@app.get("/admin/entradas")
@admin_required
def admin_entradas():
    rows = db().execute("SELECT * FROM entradas ORDER BY epoch DESC, rec_no DESC LIMIT 500").fetchall()
    return render_template("entradas.html", rows=rows, local=NOME_LOCAL, tem_logo=bool(logo_arquivo()),
                           telegram_ok=bool(TELEGRAM_TOKEN and TELEGRAM_CHAT_ID))


@app.get("/admin/entradas.csv")
@admin_required
def admin_entradas_csv():
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["data_hora", "nome", "id_facial", "celular", "resultado", "metodo"])
    for r in db().execute(
        "SELECT e.*, c.telefone FROM entradas e LEFT JOIN cadastros c ON c.id=e.cad_id ORDER BY e.epoch DESC"
    ):
        w.writerow([r["quando"], r["nome"], r["user_id"], r["telefone"] or "",
                    "liberado" if r["liberado"] else "negado", r["metodo"]])
    return Response("\ufeff" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=entradas-sala-vip.csv"})


@app.post("/admin/telegram-teste")
@admin_required
def admin_telegram_teste():
    ok = telegram(f"🔔 Teste da {NOME_LOCAL}: o Telegram está funcionando.")
    return Response("Mensagem de teste enviada." if ok else "Falhou: confira TELEGRAM_TOKEN e TELEGRAM_CHAT_ID no .env.",
                    200 if ok else 502)


@app.post("/admin/backup-agora")
@admin_required
def admin_backup_agora():
    ok = enviar_backup()
    return Response("Backup enviado para o Telegram." if ok else "Falhou: confira o Telegram em /admin/entradas.",
                    200 if ok else 502)


@app.get("/admin/qrcode.png")
@admin_required
def admin_qrcode_png():
    img = qrcode.make(PUBLIC_URL + "/cadastro", box_size=12, border=2)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return Response(buf.getvalue(), mimetype="image/png")


threading.Thread(target=manutencao, daemon=True).start()
threading.Thread(target=coletor, daemon=True).start()
threading.Thread(target=agendador_backup, daemon=True).start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(env("PORT", "8080")))

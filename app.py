"""Servidor de cadastro da Sala VIP -> facial Intelbras.

Fluxo: QR code na porta -> /cadastro (celular, tira selfie) -> servidor grava ->
(aprovação automática ou manual em /admin) -> envia usuário + face ao facial ->
a pessoa olha para o facial e a porta abre.
"""
import base64
import csv
import hashlib
import hmac
import io
import json
import secrets
from urllib.parse import urlsplit
import zipfile
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from functools import wraps
from zoneinfo import ZoneInfo

import pyzipper
import requests

import qrcode
from flask import Flask, Response, g, jsonify, redirect, render_template, request, url_for
from PIL import Image, ImageOps

import rede as rede_mod
from haiqing import HaiqingError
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
TELEGRAM_CHAT_U1 = env("TELEGRAM_CHAT_U1", "")  # grupo separado para os avisos dos faciais da Unidade 1
TELEGRAM_CADASTROS = env("TELEGRAM_CADASTROS", "1") == "1"  # avisa cada cadastro novo (com a selfie)
TELEGRAM_NEGADOS = env("TELEGRAM_NEGADOS", "0") == "1"  # avisa também tentativas negadas
TELEGRAM_BOTOES = env("TELEGRAM_BOTOES", "1") == "1"  # botões Aprovar/Recusar na mensagem de cadastro pendente
TELEGRAM_FOTO_ENTRADA = env("TELEGRAM_FOTO_ENTRADA", "0") == "1"  # selfie em cada aviso de entrada (LGPD: padrão não)
RETER_DIAS = int(env("RETER_DIAS", "30"))  # apaga foto e CPF de revogados/recusados/substituídos após N dias
BACKUP_SENHA = env("BACKUP_SENHA", "")  # senha do ZIP do backup (AES-256); vazio = backup sem fotos e sem CPF
BACKUP_HORA = int(env("BACKUP_HORA", "23"))  # hora (Brasília) do backup diário no Telegram; -1 desliga
FUSO = ZoneInfo(env("FUSO", "America/Sao_Paulo"))
ID_BASE = int(env("ID_BASE", "90000"))  # IDs no facial: 90001, 90002... (não colide com outros cadastros)
# QR code que muda sozinho (tela na porta): só quem está na porta tem o código válido
CODIGO_MINUTOS = max(1, int(env("CODIGO_MINUTOS", "5")))  # o código troca a cada N minutos (vale 2 janelas)
CADASTRO_SEGREDO = env("CADASTRO_SEGREDO", "") or hashlib.sha256(("salavip-qr:" + ADMIN_PASS).encode()).hexdigest()
# cadastro sem o código da tela (QR impresso, link repassado): aprovacao | bloquear | liberar
CADASTRO_SEM_CODIGO = env("CADASTRO_SEM_CODIGO", "aprovacao").strip().lower()
TELA_CHAVE = env("TELA_CHAVE", "")  # chave da tela da porta: /tela-qr?chave=...; vazio = pede senha do painel
# faciais de outras portas (Sala VIP e banheiros da Unidade 1); sem o arquivo, nada muda
LEITORES_ARQUIVO = env("LEITORES_ARQUIVO", os.path.join(os.path.dirname(os.path.abspath(__file__)), "leitores.json"))
CADASTRO_LIMITE_HORA = int(env("CADASTRO_LIMITE_HORA", "5"))  # cadastros por IP por hora; 0 = sem limite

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
    c.executescript(SCHEMA + rede_mod.SCHEMA)
    # colunas novas em bancos já existentes
    # liberado_rede: só quem se cadastrou já sabendo das outras portas (ou foi liberado no painel) vai para elas
    for coluna in ("dispositivo TEXT", "remover_pendente INTEGER NOT NULL DEFAULT 0", "banheiro TEXT",
                   "liberado_rede INTEGER NOT NULL DEFAULT 0"):
        try:
            c.execute(f"ALTER TABLE cadastros ADD COLUMN {coluna}")
        except sqlite3.OperationalError:
            pass  # já existe


def conectar():
    con = sqlite3.connect(DB_PATH, timeout=15)
    con.row_factory = sqlite3.Row
    return con


def agora():
    return datetime.now().replace(microsecond=0)


def facial_id(cad_id):
    return ID_BASE + int(cad_id)


def foto_path(cad_id):
    return os.path.join(FOTOS_DIR, f"{cad_id}.jpg")


rede = rede_mod.Rede(rede_mod.carregar(LEITORES_ARQUIVO), conectar, foto_path, ID_BASE, app.logger, FUSO)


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
            "UPDATE cadastros SET status='ativo', valido_de=?, valido_ate=?, erro=NULL, remover_pendente=0, "
            "atualizado_em=? WHERE id=?",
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
    rede.avisar()
    return ok


def remover(cad_id, novo_status):
    """Tira a pessoa do facial. Se o facial estiver fora do ar, marca remover_pendente
    e a manutenção tenta de novo a cada minuto até conseguir (senão a pessoa continuaria entrando)."""
    try:
        facial.remove_user(facial_id(cad_id))
        erro, pendente = None, 0
    except IntelbrasError as e:
        erro, pendente = f"Ainda no facial, tentando remover de novo: {e}", 1
    db().execute(
        "UPDATE cadastros SET status=?, erro=?, remover_pendente=?, atualizado_em=? WHERE id=?",
        (novo_status, erro, pendente, agora().isoformat(), cad_id),
    )
    db().commit()
    rede.avisar()
    return not pendente


def apagar_dados_antigos():
    """LGPD: quem saiu (revogado, recusado, substituído, expirado) há mais de RETER_DIAS
    tem a selfie e o CPF apagados do servidor. Nome e celular ficam para o histórico de entradas.
    Só apaga depois de confirmado que a pessoa já saiu do facial."""
    if RETER_DIAS < 0:
        return 0
    limite = (agora() - timedelta(days=RETER_DIAS)).isoformat()
    n = 0
    for r in db().execute(
        "SELECT id FROM cadastros WHERE status IN ('revogado','recusado','substituido','expirado') "
        "AND remover_pendente=0 AND atualizado_em < ? "
        "AND id NOT IN (SELECT cad_id FROM envios WHERE no_facial=1)", (limite,)
    ).fetchall():
        try:
            os.remove(foto_path(r["id"]))
            n += 1
        except FileNotFoundError:
            pass
        db().execute("UPDATE cadastros SET documento=NULL WHERE id=? AND documento IS NOT NULL", (r["id"],))
    db().commit()
    return n


def remover_pendentes():
    """Refaz as remoções que falharam (revogado/substituído/expirado com o facial fora do ar)."""
    for r in db().execute("SELECT id, nome, status FROM cadastros WHERE remover_pendente=1").fetchall():
        try:
            facial.remove_user(facial_id(r["id"]))
        except IntelbrasError:
            continue
        db().execute(
            "UPDATE cadastros SET remover_pendente=0, erro=NULL, atualizado_em=? WHERE id=? AND remover_pendente=1",
            (agora().isoformat(), r["id"]),
        )
        db().commit()
        telegram(f"✅ {r['nome']} foi removido do facial da {NOME_LOCAL} ({r['status']}).")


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
                remover_pendentes()
                apagar_dados_antigos()
        except Exception as e:  # nunca derrubar a thread
            app.logger.warning("manutencao: %s", e)
        time.sleep(60)


# ---------------- Telegram ----------------
def telegram(texto, foto=None, botoes=None, chat=None):
    """Manda mensagem (e foto opcional) para o grupo/conversa do Telegram. Nunca levanta erro.
    botoes: lista de (texto, dado) que viram botões embaixo da mensagem."""
    chat = chat or TELEGRAM_CHAT_ID
    if not (TELEGRAM_TOKEN and chat):
        return False
    base = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"
    extra = {}
    if botoes:
        extra["reply_markup"] = json.dumps({"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in botoes]]})
    try:
        if foto:
            r = requests.post(f"{base}/sendPhoto", data={"chat_id": chat, "caption": texto, **extra},
                              files={"photo": ("foto.jpg", foto, "image/jpeg")}, timeout=20)
        else:
            r = requests.post(f"{base}/sendMessage", data={"chat_id": chat, "text": texto, **extra},
                              timeout=20)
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
METODOS = {"15": "rosto", "1": "cartão", "0": "senha", "4": "digital", "21": "QR code", "41": "abertura remota", "5": "botão de saída"}
TELEGRAM_BOTAO_SAIDA = env("TELEGRAM_BOTAO_SAIDA", "0") == "1"  # avisa também quem sai pelo botão (padrão: não avisa)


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
            saida_botao = liberado and not uid and r.get("Method", "") == "5"
            if not pelo_painel and not (saida_botao and not TELEGRAM_BOTAO_SAIDA):
                # aberturas pelo painel já foram avisadas na hora do clique; saída pelo botão só fica no histórico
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
                         ler_foto(cad_id) if (cad_id and TELEGRAM_FOTO_ENTRADA) else None)
            elif TELEGRAM_NEGADOS:
                telegram(f"⛔ Acesso negado na {NOME_LOCAL}\n👤 {nome or 'rosto não reconhecido'}\n🕒 {hora}")
    finally:
        con.close()


# ---------------- backup diário no Telegram ----------------
def montar_backup():
    """ZIP com cópia consistente do banco, planilhas de cadastros e entradas e as selfies
    (as fotos só entram se o arquivo couber no limite de 50 MB do Telegram).
    Com BACKUP_SENHA: ZIP trancado com AES-256 (abre no 7-Zip/WinRAR com a senha).
    Sem senha: vai só a planilha, sem banco, sem fotos e sem CPF (LGPD)."""
    buf = io.BytesIO()
    copia = DB_PATH + ".backup"
    src, dst = sqlite3.connect(DB_PATH), sqlite3.connect(copia)
    src.backup(dst)
    src.close(); dst.close()
    con = sqlite3.connect(copia)
    completo = bool(BACKUP_SENHA)
    with pyzipper.AESZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED,
                             encryption=pyzipper.WZ_AES if completo else None) as z:
        if completo:
            z.setpassword(BACKUP_SENHA.encode())
            z.write(copia, "salavip.db")
        for tabela, nome in (("cadastros", "cadastros.csv"), ("entradas", "entradas.csv")):
            cur = con.execute(f"SELECT * FROM {tabela}")
            cols = [d[0] for d in cur.description]
            tirar = set() if completo else {i for i, c in enumerate(cols) if c in ("documento", "dispositivo", "bruto", "banheiro")}
            t = io.StringIO()
            w = csv.writer(t, delimiter=";")
            w.writerow([c for i, c in enumerate(cols) if i not in tirar])
            w.writerows([[v for i, v in enumerate(row) if i not in tirar] for row in cur.fetchall()])
            z.writestr(nome, "\ufeff" + t.getvalue())
        total = sum(os.path.getsize(os.path.join(FOTOS_DIR, f)) for f in os.listdir(FOTOS_DIR))
        fotos = completo and total < 40 * 1024 * 1024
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
               + ("\n🔒 Arquivo com senha: abra com o 7-Zip." if BACKUP_SENHA else
                  "\n⚠️ Sem BACKUP_SENHA no .env: foi só a planilha, sem fotos e sem CPF.")
               + ("" if fotos or not BACKUP_SENHA else "\n(fotos não incluídas: passaram de 40 MB)"))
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


def aviso_rede(leitor, quando_dt, nome, liberado, similaridade):
    """Avisa, no grupo da Unidade 1, quem passou num facial de lá (Sala VIP ou banheiro)."""
    if not TELEGRAM_CHAT_U1:  # sem grupo próprio configurado, só fica no histórico (não vai para o da Unidade 2)
        return
    hora = quando_dt.strftime("%d/%m %H:%M")
    quem = nome or ("rosto reconhecido" if liberado else "rosto não reconhecido")
    if liberado:
        telegram(f"✅ Entrou na Unidade 1 · {leitor.nome}\n👤 {quem}\n🕒 {hora}", chat=TELEGRAM_CHAT_U1)
    elif TELEGRAM_NEGADOS:
        telegram(f"⛔ Acesso negado na Unidade 1 · {leitor.nome}\n👤 {quem}\n🕒 {hora}", chat=TELEGRAM_CHAT_U1)


def coletor_rede():
    rede.coletar_rodar(aviso_rede)


def anteriores(cad_id, telefone, documento):
    """Cadastros ativos (ou aguardando reenvio) com o mesmo celular ou CPF."""
    if not telefone and not documento:
        return []
    return db().execute(
        "SELECT id, dispositivo FROM cadastros WHERE id<>? AND status IN ('ativo','erro') AND "
        "((telefone<>'' AND telefone=?) OR (documento<>'' AND documento=?))",
        (cad_id, telefone, documento),
    ).fetchall()


def substituir_anteriores(cad_id, telefone, documento):
    """A foto nova substitui a antiga no facial em vez de ocupar outra vaga.
    Só chamar quando já se sabe que é a mesma pessoa (mesmo celular físico ou aprovado no painel)."""
    for r in anteriores(cad_id, telefone, documento):
        remover(r["id"], "substituido")


def aprovar(cad_id):
    """Aprovação manual (painel ou Telegram): o cadastro novo substitui o antigo da mesma pessoa."""
    row = db().execute("SELECT telefone, documento FROM cadastros WHERE id=?", (cad_id,)).fetchone()
    if not row:
        return False
    substituir_anteriores(cad_id, row["telefone"], row["documento"])
    return ativar(cad_id)


def recusar(cad_id):
    db().execute("UPDATE cadastros SET status='recusado', atualizado_em=? WHERE id=?", (agora().isoformat(), cad_id))
    db().commit()


# ---------------- botões Aprovar/Recusar no Telegram ----------------
def tratar_botao(cb):
    """Trata um clique em botão do Telegram (callback_query). Só aceita cliques vindos
    da conversa configurada em TELEGRAM_CHAT_ID e só mexe em cadastros pendentes.
    Devolve o texto mostrado para quem clicou."""
    msg = cb.get("message") or {}
    if str((msg.get("chat") or {}).get("id")) != str(TELEGRAM_CHAT_ID):
        return "Conversa não autorizada."
    try:
        acao, cad = (cb.get("data") or "").split(":", 1)
        cad_id = int(cad)
    except ValueError:
        return "Botão inválido."
    if acao not in ("aprovar", "recusar"):
        return "Botão inválido."
    row = db().execute("SELECT nome, status FROM cadastros WHERE id=?", (cad_id,)).fetchone()
    if not row:
        return "Cadastro não encontrado."
    if row["status"] != "pendente":
        nomes = {"ativo": "já aprovado", "recusado": "já recusado", "erro": "aprovado, aguardando o facial aceitar",
                 "revogado": "revogado", "substituido": "substituído por um cadastro mais novo"}
        return f"Esse cadastro está: {nomes.get(row['status'], row['status'])}."
    quem = ((cb.get("from") or {}).get("first_name") or "alguém").strip()
    if acao == "recusar":
        recusar(cad_id)
        return f"❌ Recusado por {quem}"
    if aprovar(cad_id):
        return f"✅ Aprovado por {quem}: já pode entrar"
    erro = db().execute("SELECT erro FROM cadastros WHERE id=?", (cad_id,)).fetchone()["erro"] or ""
    return (f"⚠️ Aprovado por {quem}, mas o facial não aceitou ainda; o sistema tenta de novo a cada minuto."
            f"\nMotivo: {erro[:300]}")


def _tg(metodo, **dados):
    return requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{metodo}", data=dados, timeout=35)


def ouvir_botoes():
    """Fica escutando os cliques nos botões do Telegram (long polling, sem abrir porta no servidor)."""
    offset = None
    while True:
        try:
            params = {"timeout": 25, "allowed_updates": json.dumps(["callback_query"])}
            if offset is not None:
                params["offset"] = offset
            r = requests.get(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates", params=params, timeout=35)
            if not r.ok:
                time.sleep(15)
                continue
            for u in r.json().get("result", []):
                offset = u["update_id"] + 1
                cb = u.get("callback_query")
                if not cb:
                    continue
                # responde na hora (o envio ao facial pode levar até ~20 s e o Telegram desiste antes)
                _tg("answerCallbackQuery", callback_query_id=cb["id"], text="Processando...")
                with app.app_context():
                    resposta = tratar_botao(cb)
                m = cb.get("message") or {}
                if m.get("chat") and not resposta.startswith(("Conversa", "Botão")):
                    legenda = (m.get("caption") or m.get("text") or "") + "\n\n" + resposta
                    metodo = "editMessageCaption" if m.get("caption") is not None else "editMessageText"
                    campo = "caption" if metodo == "editMessageCaption" else "text"
                    _tg(metodo, chat_id=m["chat"]["id"], message_id=m["message_id"], **{campo: legenda[:1000]},
                        reply_markup=json.dumps({"inline_keyboard": []}))
        except Exception as e:  # nunca derrubar a thread
            app.logger.warning("botoes telegram: %s", e)
            time.sleep(15)


# ---------------- proteção do cadastro ----------------
def codigo_qr(janela=None):
    """Código que vai no QR da tela da porta; troca a cada CODIGO_MINUTOS."""
    if janela is None:
        janela = int(time.time() // (CODIGO_MINUTOS * 60))
    return hmac.new(CADASTRO_SEGREDO.encode(), str(janela).encode(), hashlib.sha256).hexdigest()[:12]


def codigo_valido(codigo):
    if not codigo:
        return False
    janela = int(time.time() // (CODIGO_MINUTOS * 60))
    return any(hmac.compare_digest(codigo.encode(), codigo_qr(j).encode()) for j in (janela, janela - 1))


_tentativas = {}
_tentativas_lock = threading.Lock()


def ip_cliente():
    # o Caddy coloca o IP real do celular no fim do X-Forwarded-For
    xff = request.headers.get("X-Forwarded-For", "")
    return xff.split(",")[-1].strip() if xff else (request.remote_addr or "")


def passou_do_limite(ip):
    """Limita cadastros por IP por hora (evita encher a memória do facial com lixo)."""
    if CADASTRO_LIMITE_HORA <= 0:
        return False
    agora_s = time.time()
    with _tentativas_lock:
        lista = [t for t in _tentativas.get(ip, []) if agora_s - t < 3600]
        if len(lista) >= CADASTRO_LIMITE_HORA:
            _tentativas[ip] = lista
            return True
        lista.append(agora_s)
        _tentativas[ip] = lista
        return False


@app.before_request
def bloquear_outros_sites():
    """Ações do painel (abrir porta, revogar...) só valem se o clique veio do próprio painel.
    Sem isto, um site qualquer aberto no PC da recepção poderia apertar os botões sozinho."""
    if request.method != "POST" or not request.path.startswith("/admin"):
        return None
    origem = request.headers.get("Origin") or request.headers.get("Referer") or ""
    if not origem or urlsplit(origem).netloc != request.host:
        return Response("Ação bloqueada: use os botões do próprio painel.", 403)
    return None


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


COOKIE_DISP = "salavip_disp"


@app.get("/cadastro")
def cadastro():
    codigo = request.args.get("c", "")
    bloqueado = CADASTRO_SEM_CODIGO == "bloquear" and not codigo_valido(codigo)
    resp = Response(render_template("cadastro.html", local=NOME_LOCAL, tem_logo=bool(logo_arquivo()),
                                    codigo=codigo, bloqueado=bloqueado,
                                    na_rede=rede.recebe_cadastros,
                                    portas=[x.nome for x in rede.leitores if x.recebe and not x.banheiro], pedir_banheiro=rede.tem_banheiro))
    if not request.cookies.get(COOKIE_DISP):
        # identifica este celular: o recadastro só substitui a foto antiga se vier do mesmo aparelho
        resp.set_cookie(COOKIE_DISP, secrets.token_hex(16), max_age=5 * 365 * 86400, httponly=True,
                        samesite="Lax", secure=PUBLIC_URL.startswith("https"))
    return resp


@app.post("/api/cadastro")
def api_cadastro():
    nome = (request.form.get("nome") or "").strip()[:80]
    telefone = (request.form.get("telefone") or "").strip()[:30]
    documento = (request.form.get("documento") or "").strip()[:30]
    consentimento = request.form.get("consentimento") == "1"
    banheiro = request.form.get("banheiro") or None
    # a página avisa que o cadastro também vale nas outras portas; página antiga aberta no celular não avisava
    na_rede = 1 if rede.recebe_cadastros and request.form.get("rede") == "1" else 0
    foto = request.files.get("foto")
    dispositivo = (request.cookies.get(COOKIE_DISP) or "")[:64]
    com_codigo = codigo_valido(request.form.get("c", ""))
    if not com_codigo and CADASTRO_SEM_CODIGO == "bloquear":
        return jsonify(ok=False, erro="Escaneie o QR code da tela na porta da Sala VIP para se cadastrar."), 403
    if passou_do_limite(ip_cliente()):
        return jsonify(ok=False, erro="Muitas tentativas. Tente de novo mais tarde."), 429
    if len(nome) < 3:
        return jsonify(ok=False, erro="Informe seu nome completo."), 400
    if not consentimento:
        return jsonify(ok=False, erro="É preciso aceitar o uso da imagem para o acesso."), 400
    if banheiro not in (None, *rede_mod.BANHEIROS) or (na_rede and rede.tem_banheiro and not banheiro):
        return jsonify(ok=False, erro="Marque o sexo: masculino ou feminino."), 400
    if not foto:
        return jsonify(ok=False, erro="Tire uma foto do seu rosto."), 400
    try:
        jpeg = preparar_foto(foto.read())
    except Exception:
        return jsonify(ok=False, erro="Não foi possível ler a foto. Tente de novo."), 400

    ts = agora().isoformat()
    cur = db().execute(
        "INSERT INTO cadastros (nome, telefone, documento, dispositivo, banheiro, liberado_rede, criado_em, atualizado_em) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (nome, telefone, documento, dispositivo, banheiro, na_rede, ts, ts),
    )
    cad_id = cur.lastrowid
    db().commit()
    with open(foto_path(cad_id), "wb") as f:
        f.write(jpeg)

    # Por que iria para aprovação manual em vez de liberar sozinho?
    motivo = None
    if not com_codigo and CADASTRO_SEM_CODIGO != "liberar":
        motivo = "Cadastro sem o QR code da tela da porta (link repassado ou QR impresso)."
    conflitos = anteriores(cad_id, telefone, documento)
    if conflitos and not all(dispositivo and r["dispositivo"] == dispositivo for r in conflitos):
        # mesmo celular/CPF digitado, mas de outro aparelho: pode ser alguém tentando tomar o lugar de outra pessoa
        ids = ", ".join("#" + str(r["id"]) for r in conflitos)
        motivo = f"Mesmo celular/CPF do cadastro {ids}, feito de outro aparelho. Ao aprovar, o antigo é substituído."

    if AUTO_APROVAR and not motivo:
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
    if motivo:
        db().execute("UPDATE cadastros SET erro=? WHERE id=?", (motivo, cad_id))
        db().commit()
        if AUTO_APROVAR:  # quem conta com tudo automático precisa saber que tem alguém esperando
            threading.Thread(
                target=telegram,
                args=(f"⏳ Cadastro aguardando aprovação na {NOME_LOCAL}\n👤 {nome}\n📱 {telefone or '-'}"
                      f"\n❓ {motivo}", jpeg,
                      [("✅ Aprovar", f"aprovar:{cad_id}"), ("❌ Recusar", f"recusar:{cad_id}")] if TELEGRAM_BOTOES else None),
                daemon=True,
            ).start()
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
        if not auth or not hmac.compare_digest((auth.password or "").encode(), ADMIN_PASS.encode()):
            return Response("Login necessário", 401, {"WWW-Authenticate": 'Basic realm="Sala VIP"'})
        return fn(*a, **kw)

    return wrap


@app.get("/admin")
@admin_required
def admin():
    rows = db().execute("SELECT * FROM cadastros ORDER BY id DESC LIMIT 300").fetchall()
    envios = {}
    for e in db().execute("SELECT * FROM envios"):
        x = rede.leitor(e["leitor"])
        if x:
            envios.setdefault(e["cad_id"], []).append({"nome": x.nome, "erro": e["erro"]})
    return render_template(
        "admin.html", leitores=rede.leitores, envios=envios, banheiros=rede_mod.BANHEIROS, rows=rows, local=NOME_LOCAL, auto=AUTO_APROVAR, validade=VALIDADE_HORAS, facial_host=FACIAL_HOST, tem_logo=bool(logo_arquivo())
    )


@app.get("/admin/foto/<int:cad_id>")
@admin_required
def admin_foto(cad_id):
    foto = ler_foto(cad_id)
    if foto is None:  # apagada pela regra de LGPD (RETER_DIAS)
        return Response(status=404)
    return Response(foto, mimetype="image/jpeg")


@app.post("/admin/<int:cad_id>/rede")
@admin_required
def admin_rede(cad_id):
    """Libera (ou tira) alguém nas outras portas e define o banheiro."""
    banheiro = request.form.get("banheiro") or None
    if banheiro not in (None, *rede_mod.BANHEIROS):
        return Response("Banheiro inválido.", 400)
    db().execute("UPDATE cadastros SET liberado_rede=?, banheiro=? WHERE id=?",
                 (1 if request.form.get("liberado") == "1" else 0, banheiro, cad_id))
    db().commit()
    rede.avisar()
    return redirect(url_for("admin"))


@app.post("/admin/leitor/<leitor>/abrir")
@admin_required
def admin_leitor_abrir(leitor):
    x = rede.leitor(leitor)
    if not x:
        return Response(status=404)
    quem = (request.authorization.username or "").strip() or "sem nome"
    try:
        x.facial.open_door()
    except HaiqingError as e:
        return Response(f"Erro: {e}", 502)
    hora = datetime.now(FUSO).strftime("%d/%m %H:%M")
    threading.Thread(target=telegram, args=(f"🔓 {quem} abriu pelo painel: {x.nome}\n🕒 {hora}",), daemon=True).start()
    return redirect(url_for("admin"))


@app.get("/admin/leitor/<leitor>/testar")
@admin_required
def admin_leitor_testar(leitor):
    x = rede.leitor(leitor)
    if not x:
        return Response(status=404)
    try:
        return jsonify(ok=True, leitor=x.nome, device_id=x.facial.info().get("DeviceID"))
    except HaiqingError as e:
        return jsonify(ok=False, leitor=x.nome, erro=str(e)), 502


@app.post("/admin/<int:cad_id>/<acao>")
@admin_required
def admin_acao(cad_id, acao):
    if acao == "aprovar":
        aprovar(cad_id)
    elif acao == "reenviar":
        ativar(cad_id)
    elif acao == "recusar":
        recusar(cad_id)
    elif acao == "revogar":
        if not remover(cad_id, "revogado"):
            row = db().execute("SELECT nome FROM cadastros WHERE id=?", (cad_id,)).fetchone()
            threading.Thread(target=telegram, daemon=True, args=(
                f"⚠️ Não consegui tirar {row['nome'] if row else cad_id} do facial da {NOME_LOCAL} agora "
                "(facial ou VPN fora do ar). Vou tentar de novo sozinho a cada minuto.",)).start()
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
    con = db()
    rows = []
    for r in con.execute("SELECT * FROM entradas ORDER BY epoch DESC, rec_no DESC LIMIT 500"):
        rows.append({"epoch": r["epoch"], "quando": r["quando"], "nome": r["nome"], "user_id": r["user_id"],
                     "cad_id": r["cad_id"], "metodo": r["metodo"], "liberado": r["liberado"], "porta": NOME_LOCAL})
    nomes = {x.id: x.nome for x in rede.leitores}
    for r in con.execute("SELECT * FROM entradas_rede ORDER BY epoch DESC LIMIT 500"):
        rows.append({"epoch": r["epoch"], "quando": r["quando"], "nome": r["nome"], "user_id": None,
                     "cad_id": r["cad_id"], "metodo": "rosto", "liberado": r["liberado"],
                     "porta": "Unidade 1 · " + nomes.get(r["leitor"], r["leitor"])})
    rows.sort(key=lambda r: r["epoch"], reverse=True)
    return render_template("entradas.html", rows=rows[:500], local=NOME_LOCAL, tem_logo=bool(logo_arquivo()),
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


def qr_png(url):
    img = qrcode.make(url, box_size=12, border=2)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


@app.get("/tela-qr")
def tela_qr():
    """Tela da porta (TV/tablet): QR code que muda a cada CODIGO_MINUTOS.
    Abra uma vez em /tela-qr?chave=TELA_CHAVE e deixe na tela; ela se atualiza sozinha."""
    if TELA_CHAVE:
        if not hmac.compare_digest(request.args.get("chave", "").encode(), TELA_CHAVE.encode()):
            return Response("Chave da tela incorreta.", 403)
    else:
        auth = request.authorization
        if not auth or not hmac.compare_digest((auth.password or "").encode(), ADMIN_PASS.encode()):
            return Response("Login necessário", 401, {"WWW-Authenticate": 'Basic realm="Sala VIP"'})
    url = f"{PUBLIC_URL}/cadastro?c={codigo_qr()}"
    qr = base64.b64encode(qr_png(url)).decode()
    return render_template("tela_qr.html", local=NOME_LOCAL, qr=qr, tem_logo=bool(logo_arquivo()),
                           recarregar=min(60, CODIGO_MINUTOS * 30))


if env("SALAVIP_SEM_THREADS", "0") != "1":  # nos testes automáticos não sobe as rotinas de fundo
    threading.Thread(target=manutencao, daemon=True).start()
    threading.Thread(target=coletor, daemon=True).start()
    if rede.leitores:
        threading.Thread(target=rede.rodar, daemon=True).start()
        threading.Thread(target=coletor_rede, daemon=True).start()
    threading.Thread(target=agendador_backup, daemon=True).start()
    if TELEGRAM_BOTOES and TELEGRAM_TOKEN and TELEGRAM_CHAT_ID:
        threading.Thread(target=ouvir_botoes, daemon=True).start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(env("PORT", "8080")))

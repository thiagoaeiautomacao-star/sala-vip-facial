"""Testes das proteções do cadastro e do painel (rodam sem o facial de verdade).

Rodar:  pip install pytest  &&  python -m pytest -q
"""
import base64
import io
import os
import sys
import tempfile

import pytest
from PIL import Image

_tmp = tempfile.mkdtemp()
os.environ.update(
    DB_PATH=os.path.join(_tmp, "t.db"), FOTOS_DIR=os.path.join(_tmp, "fotos"), SALAVIP_SEM_THREADS="1",
    ADMIN_PASS="senha-teste", PUBLIC_URL="https://vip.exemplo", AUTO_APROVAR="1",
    CADASTRO_SEM_CODIGO="aprovacao", CADASTRO_LIMITE_HORA="0", TELEGRAM_TOKEN="", TELEGRAM_CHAT_ID="",
)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as A  # noqa: E402
from intelbras import IntelbrasError  # noqa: E402


class FacialFalso:
    def __init__(self):
        self.usuarios, self.fora_do_ar, self.portas_abertas = set(), False, 0

    def _checa(self):
        if self.fora_do_ar:
            raise IntelbrasError("facial fora do ar")

    def enroll(self, uid, *_):
        self._checa()
        self.usuarios.add(uid)

    def remove_user(self, uid):
        self._checa()
        self.usuarios.discard(uid)

    def open_door(self):
        self._checa()
        self.portas_abertas += 1


@pytest.fixture(autouse=True)
def limpo(monkeypatch):
    f = FacialFalso()
    monkeypatch.setattr(A, "facial", f)
    with A.app.app_context():
        A.db().execute("DELETE FROM cadastros")
        A.db().commit()
    A._tentativas.clear()
    yield f


def selfie():
    buf = io.BytesIO()
    Image.new("RGB", (300, 400), (200, 150, 120)).save(buf, "JPEG")
    return buf.getvalue()


def cadastrar(cliente, telefone="16999990000", codigo=None, nome="Fulano de Tal"):
    dados = {"nome": nome, "telefone": telefone, "consentimento": "1", "foto": (io.BytesIO(selfie()), "s.jpg")}
    if codigo is not None:
        dados["c"] = codigo
    return cliente.post("/api/cadastro", data=dados, content_type="multipart/form-data").get_json()


def novo_celular():
    c = A.app.test_client()
    c.get("/cadastro")  # recebe o cookie que identifica o aparelho
    return c


ADMIN = {"Authorization": "Basic " + base64.b64encode(b"recepcao:senha-teste").decode()}


# ---- 1. cadastro só libera sozinho com o QR da tela ----
def test_com_codigo_da_tela_libera_na_hora(limpo):
    r = cadastrar(novo_celular(), codigo=A.codigo_qr())
    assert r["status"] == "ativo" and A.facial_id(r["id"]) in limpo.usuarios


def test_sem_codigo_vai_para_aprovacao(limpo):
    r = cadastrar(novo_celular())
    assert r["status"] == "pendente" and not limpo.usuarios


def test_codigo_velho_nao_vale():
    assert not A.codigo_valido(A.codigo_qr(0))
    assert A.codigo_valido(A.codigo_qr())


def test_modo_bloquear(monkeypatch, limpo):
    monkeypatch.setattr(A, "CADASTRO_SEM_CODIGO", "bloquear")
    r = novo_celular().post("/api/cadastro", data={"nome": "Fulano"})
    assert r.status_code == 403 and not limpo.usuarios


def test_limite_por_ip(monkeypatch):
    monkeypatch.setattr(A, "CADASTRO_LIMITE_HORA", 2)
    c = novo_celular()
    assert cadastrar(c, telefone="1")["ok"] and cadastrar(c, telefone="2")["ok"]
    r = c.post("/api/cadastro", data={"nome": "Fulano"})
    assert r.status_code == 429


# ---- 2. recadastro com celular de outra pessoa não derruba ela ----
def test_mesmo_aparelho_substitui(limpo):
    c = novo_celular()
    a = cadastrar(c, codigo=A.codigo_qr())
    b = cadastrar(c, codigo=A.codigo_qr())
    assert b["status"] == "ativo"
    assert limpo.usuarios == {A.facial_id(b["id"])}


def test_outro_aparelho_com_mesmo_celular_nao_tira_a_vitima(limpo):
    vitima = cadastrar(novo_celular(), codigo=A.codigo_qr())
    golpe = cadastrar(novo_celular(), codigo=A.codigo_qr())
    assert golpe["status"] == "pendente"
    assert limpo.usuarios == {A.facial_id(vitima["id"])}


def test_aprovar_no_painel_substitui(limpo):
    antigo = cadastrar(novo_celular(), codigo=A.codigo_qr())
    novo = cadastrar(novo_celular(), codigo=A.codigo_qr())
    c = A.app.test_client()
    c.post(f"/admin/{novo['id']}/aprovar", headers={**ADMIN, "Origin": "http://localhost"})
    assert limpo.usuarios == {A.facial_id(novo["id"])}
    assert A.facial_id(antigo["id"]) not in limpo.usuarios


# ---- 3. revogar com o facial fora do ar é refeito depois ----
def test_revogar_offline_tenta_de_novo(limpo):
    r = cadastrar(novo_celular(), codigo=A.codigo_qr())
    limpo.fora_do_ar = True
    c = A.app.test_client()
    c.post(f"/admin/{r['id']}/revogar", headers={**ADMIN, "Origin": "http://localhost"})
    assert A.facial_id(r["id"]) in limpo.usuarios  # ainda lá
    with A.app.app_context():
        A.remover_pendentes()  # facial ainda fora: continua pendente
        assert A.db().execute("SELECT remover_pendente FROM cadastros WHERE id=?", (r["id"],)).fetchone()[0] == 1
        limpo.fora_do_ar = False
        A.remover_pendentes()
        assert A.db().execute("SELECT remover_pendente FROM cadastros WHERE id=?", (r["id"],)).fetchone()[0] == 0
    assert A.facial_id(r["id"]) not in limpo.usuarios


# ---- 4. outro site não consegue apertar os botões do painel ----
def test_abrir_porta_de_outro_site_bloqueado(limpo):
    c = A.app.test_client()
    assert c.post("/admin/abrir-porta", headers={**ADMIN, "Origin": "https://site-malicioso.com"}).status_code == 403
    assert c.post("/admin/abrir-porta", headers=ADMIN).status_code == 403  # sem origem
    assert limpo.portas_abertas == 0
    assert c.post("/admin/abrir-porta", headers={**ADMIN, "Origin": "http://localhost"}).status_code == 302
    assert limpo.portas_abertas == 1


def test_tela_qr_pede_senha_ou_chave(monkeypatch):
    c = A.app.test_client()
    assert c.get("/tela-qr").status_code == 401
    assert c.get("/tela-qr", headers=ADMIN).status_code == 200
    monkeypatch.setattr(A, "TELA_CHAVE", "tv123")
    assert c.get("/tela-qr?chave=errada").status_code == 403
    assert c.get("/tela-qr?chave=tv123").status_code == 200


# ---- botões Aprovar/Recusar no Telegram ----
def _clique(cad_id, acao="aprovar", chat="555"):
    return {"id": "x", "data": f"{acao}:{cad_id}", "from": {"first_name": "Thiago"},
            "message": {"message_id": 1, "chat": {"id": int(chat)}, "caption": "⏳ ..."}}


def test_aprovar_pelo_telegram(monkeypatch, limpo):
    monkeypatch.setattr(A, "TELEGRAM_CHAT_ID", "555")
    antigo = cadastrar(novo_celular(), codigo=A.codigo_qr())
    novo = cadastrar(novo_celular(), codigo=A.codigo_qr())
    with A.app.app_context():
        assert A.tratar_botao(_clique(novo["id"])).startswith("✅")
        assert "já aprovado" in A.tratar_botao(_clique(novo["id"]))  # segundo clique não faz nada
    assert limpo.usuarios == {A.facial_id(novo["id"])}
    assert A.facial_id(antigo["id"]) not in limpo.usuarios


def test_recusar_pelo_telegram(monkeypatch, limpo):
    monkeypatch.setattr(A, "TELEGRAM_CHAT_ID", "555")
    r = cadastrar(novo_celular())
    with A.app.app_context():
        assert A.tratar_botao(_clique(r["id"], "recusar")).startswith("❌")
        assert A.db().execute("SELECT status FROM cadastros WHERE id=?", (r["id"],)).fetchone()[0] == "recusado"
    assert not limpo.usuarios


def test_botao_de_outra_conversa_ignorado(monkeypatch, limpo):
    monkeypatch.setattr(A, "TELEGRAM_CHAT_ID", "555")
    r = cadastrar(novo_celular())
    with A.app.app_context():
        assert A.tratar_botao(_clique(r["id"], chat="999")) == "Conversa não autorizada."
        assert A.tratar_botao({**_clique(r["id"]), "data": "abrir:1"}) == "Botão inválido."
    assert not limpo.usuarios


def test_aprovar_pelo_telegram_com_facial_fora_mostra_motivo(monkeypatch, limpo):
    monkeypatch.setattr(A, "TELEGRAM_CHAT_ID", "555")
    r = cadastrar(novo_celular())
    limpo.fora_do_ar = True
    with A.app.app_context():
        resp = A.tratar_botao(_clique(r["id"]))
        assert resp.startswith("⚠️") and "facial fora do ar" in resp
        assert "aguardando o facial" in A.tratar_botao(_clique(r["id"]))


# ---- LGPD: apagar foto e CPF de quem saiu ----
def test_apaga_foto_e_cpf_de_revogado_antigo(limpo):
    r = cadastrar(novo_celular(), codigo=A.codigo_qr())
    ativo = cadastrar(novo_celular(), telefone="16900000000", codigo=A.codigo_qr())
    with A.app.app_context():
        A.db().execute("UPDATE cadastros SET documento='123' WHERE id IN (?,?)", (r["id"], ativo["id"]))
        A.remover(r["id"], "revogado")
        assert A.apagar_dados_antigos() == 0  # ainda dentro do prazo
        A.db().execute("UPDATE cadastros SET atualizado_em='2000-01-01T00:00:00' WHERE id IN (?,?)",
                       (r["id"], ativo["id"]))
        A.db().commit()
        assert A.apagar_dados_antigos() == 1
        assert A.db().execute("SELECT documento FROM cadastros WHERE id=?", (r["id"],)).fetchone()[0] is None
        assert A.db().execute("SELECT documento FROM cadastros WHERE id=?", (ativo["id"],)).fetchone()[0] == "123"
    assert not os.path.exists(A.foto_path(r["id"])) and os.path.exists(A.foto_path(ativo["id"]))
    assert A.app.test_client().get(f"/admin/foto/{r['id']}", headers=ADMIN).status_code == 404


def test_nao_apaga_se_ainda_esta_no_facial(limpo):
    r = cadastrar(novo_celular(), codigo=A.codigo_qr())
    limpo.fora_do_ar = True
    with A.app.app_context():
        A.remover(r["id"], "revogado")
        A.db().execute("UPDATE cadastros SET atualizado_em='2000-01-01T00:00:00' WHERE id=?", (r["id"],))
        A.db().commit()
        assert A.apagar_dados_antigos() == 0
    assert os.path.exists(A.foto_path(r["id"]))


# ---- LGPD: backup com senha ----
def _arquivos_backup(dados, senha=None):
    import pyzipper
    with pyzipper.AESZipFile(io.BytesIO(dados)) as z:
        if senha:
            z.setpassword(senha.encode())
        return {n: z.read(n) for n in z.namelist()}


def test_backup_com_senha_trancado(monkeypatch):
    import pyzipper
    monkeypatch.setattr(A, "BACKUP_SENHA", "Segredo123")
    cadastrar(novo_celular(), codigo=A.codigo_qr())
    dados, *_ = A.montar_backup()
    with pytest.raises(RuntimeError):
        _arquivos_backup(dados)  # sem senha não abre
    arqs = _arquivos_backup(dados, "Segredo123")
    assert "salavip.db" in arqs and any(n.startswith("fotos/") for n in arqs)


def test_backup_sem_senha_sem_fotos_nem_cpf(monkeypatch):
    monkeypatch.setattr(A, "BACKUP_SENHA", "")
    r = cadastrar(novo_celular(), codigo=A.codigo_qr())
    with A.app.app_context():
        A.db().execute("UPDATE cadastros SET documento='99988877766' WHERE id=?", (r["id"],))
        A.db().commit()
    arqs = _arquivos_backup(A.montar_backup()[0])
    assert set(arqs) == {"cadastros.csv", "entradas.csv"}
    assert b"99988877766" not in arqs["cadastros.csv"] and b"documento" not in arqs["cadastros.csv"]


def test_saida_pelo_botao_nao_avisa_no_telegram(monkeypatch):
    """Botão de saída (Method 5) só fica no histórico; rosto e porta aberta sem rosto de outro jeito continuam avisando."""
    import time as _t
    agora_ = int(_t.time())
    regs = [
        {"RecNo": "9001", "CreateTime": str(agora_ - 1000), "UserID": "", "Status": "1", "Method": "5"},
        {"RecNo": "9002", "CreateTime": str(agora_ - 990), "UserID": "", "Status": "1", "Method": "41"},
    ]

    class F:
        def access_records(self, *_):
            return regs

    enviados = []
    monkeypatch.setattr(A, "facial", F())
    monkeypatch.setattr(A, "telegram", lambda txt, *a, **k: enviados.append(txt))
    import sqlite3
    with sqlite3.connect(A.DB_PATH) as con:
        con.execute("INSERT OR IGNORE INTO meta (k, v) VALUES ('coletor_ok', 'x')")
    A.coletar_entradas()
    with sqlite3.connect(A.DB_PATH) as con:
        metodos = {r[0]: r[1] for r in con.execute("SELECT rec_no, metodo FROM entradas WHERE rec_no IN (9001, 9002)")}
    assert metodos == {9001: "botão de saída", 9002: "abertura remota"}
    assert len(enviados) == 1 and "sem rosto" in enviados[0]

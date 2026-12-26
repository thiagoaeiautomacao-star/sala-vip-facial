"""Cadastro único: Sala VIP + faciais da Unidade 1 (entrada e banheiros), com aparelhos Haiqing simulados por HTTP."""
import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from test_seguranca import A, ADMIN, cadastrar, limpo, novo_celular, selfie  # noqa: F401
import io
import rede as R


class Aparelho:
    """Facial Haiqing de mentira, com senha e servidor HTTP de verdade."""

    def __init__(self):
        self.pessoas, self.fora_do_ar, self.recusar_foto, self.aberturas = {}, False, False, 0
        self.acessos = []  # registros de acesso (SearchControl)
        ap = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                b = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if ap.fora_do_ar:
                    return self.responde(500, {})
                if self.headers.get("Authorization") != "Basic " + base64.b64encode(b"admin:s3nha").decode():
                    return self.responde(401, {"operator": "authentication", "info": {"Result": "Fail"}})
                assert self.path == "/action/" + b["operator"]
                ok, info = ap.tratar(b["operator"], b["info"], b)
                # o Avicam da Unidade 1 responde sem o campo "code"
                self.responde(200, {"operator": b["operator"],
                                    "info": info if ok else {"Result": "Fail", "Detail": info}})

            def responde(self, st, d):
                self.send_response(st)
                self.end_headers()
                self.wfile.write(json.dumps(d).encode())

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        self.host = "127.0.0.1:%d" % self.srv.server_port
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tratar(self, op, i, corpo):
        if op == "GetSysParam":
            return True, {"DeviceID": 77}
        assert i["DeviceID"] == 77
        if op in ("AddPerson", "EditPerson"):
            if self.recusar_foto:
                return False, "picture error"
            if (i["CustomizeID"] in self.pessoas) != (op == "EditPerson"):
                return False, "id error"
            self.pessoas[i["CustomizeID"]] = base64.b64decode(corpo["picinfo"].split(",", 1)[1])
            return True, {"Result": "Ok"}
        if op == "DeletePerson":
            return (True, {"Result": "Ok"}) if self.pessoas.pop(i["CustomizeID"][0], None) else (False, "not exist")
        if op == "SearchPerson":
            return (True, {"CustomizeID": i["SearchID"]}) if int(i["SearchID"]) in self.pessoas else (False, "not exist")
        if op == "OpenDoor":
            self.aberturas += 1
            return True, {"Result": "Ok"}
        if op == "SearchControl":
            dentro = [a for a in self.acessos if i["BeginTime"] <= a["Time"] <= i["EndTime"]]
            ini, cnt = i.get("BeginNO", 0), i.get("RequestCount", 50)
            pag = dentro[ini:ini + cnt]
            return True, {"ControlNum": len(dentro), "TotalNum": len(pag), "SearchInfo": pag}
        raise AssertionError(op)


@pytest.fixture
def portas(monkeypatch, limpo):  # noqa: F811
    aps = {"entrada": Aparelho(), "m": Aparelho(), "f": Aparelho()}
    cfg = [{"id": k, "nome": k, "host": a.host, "usuario": "admin", "senha": "s3nha",
            "banheiro": {"m": "M", "f": "F"}.get(k)} for k, a in aps.items()]
    monkeypatch.setattr(A.rede, "leitores", [R.Leitor(c) for c in cfg])
    with A.conectar() as con:
        con.execute("DELETE FROM envios")
    yield aps
    for a in aps.values():
        a.srv.shutdown()
        a.srv.server_close()


def novo(banheiro, telefone, cliente=None, **extra):
    r = (cliente or novo_celular()).post("/api/cadastro", content_type="multipart/form-data", data={
        "nome": "Fulano", "telefone": telefone, "consentimento": "1", "c": A.codigo_qr(), "rede": "1",
        "foto": (io.BytesIO(selfie()), "s.jpg"), **({"banheiro": banheiro} if banheiro else {}), **extra})
    return r.get_json()


def painel(caminho, **dados):
    return A.app.test_client().post(caminho, data=dados, headers={**ADMIN, "Origin": "http://localhost"})


def ids(ap):
    return set(ap.pessoas)


def liberar_espera():
    with A.conectar() as con:
        con.execute("UPDATE envios SET proxima=0")


def test_cadastro_vai_para_entrada_e_so_o_banheiro_certo(portas):
    h, m = A.facial_id(novo("M", "1")["id"]), A.facial_id(novo("F", "2")["id"])
    A.rede.sincronizar()
    assert ids(portas["entrada"]) == {h, m} and ids(portas["m"]) == {h} and ids(portas["f"]) == {m}


def test_banheiro_obrigatorio_e_valido(portas):
    assert "masculino ou feminino" in novo(None, "1")["erro"] and "masculino ou feminino" in novo("X", "1")["erro"]


def test_pagina_antiga_ou_cadastro_antigo_fica_so_na_sala_vip(portas, limpo):  # noqa: F811
    r = cadastrar(novo_celular(), codigo=A.codigo_qr())
    A.rede.sincronizar()
    assert r["status"] == "ativo" and A.facial_id(r["id"]) in limpo.usuarios
    assert not any(ids(a) for a in portas.values())
    painel(f"/admin/{r['id']}/rede", liberado="1", banheiro="F")  # liberado à mão
    A.rede.sincronizar()
    assert ids(portas["entrada"]) == ids(portas["f"]) == {A.facial_id(r["id"])} and not ids(portas["m"])


def test_pendente_nao_entra_em_nenhuma_porta(portas):
    novo("M", "1", c="")
    A.rede.sincronizar()
    assert not any(ids(a) for a in portas.values())


def test_trocar_banheiro_no_painel(portas):
    r = novo("M", "1")
    A.rede.sincronizar()
    painel(f"/admin/{r['id']}/rede", liberado="1", banheiro="F")
    A.rede.sincronizar()
    assert not ids(portas["m"]) and ids(portas["f"]) == {A.facial_id(r["id"])}


def test_facial_fora_do_ar_nao_atrapalha_os_outros_e_se_acerta(portas):
    portas["entrada"].fora_do_ar = True
    r = novo("M", "1")
    A.rede.sincronizar()
    assert r["status"] == "ativo" and ids(portas["m"]) and not ids(portas["entrada"])
    portas["entrada"].fora_do_ar = False
    liberar_espera()
    A.rede.sincronizar()
    assert ids(portas["entrada"]) == {A.facial_id(r["id"])}


def test_revogado_com_facial_fora_sai_quando_voltar_e_foto_so_apaga_depois(portas):
    r = novo("M", "1")
    A.rede.sincronizar()
    portas["m"].fora_do_ar = True
    painel(f"/admin/{r['id']}/revogar")
    A.rede.sincronizar()
    assert not ids(portas["entrada"]) and ids(portas["m"])
    with A.app.app_context():
        A.db().execute("UPDATE cadastros SET atualizado_em='2000-01-01T00:00:00'")
        A.db().commit()
        assert A.apagar_dados_antigos() == 0
        portas["m"].fora_do_ar = False
        A.rede.sincronizar()
        assert not ids(portas["m"]) and A.apagar_dados_antigos() == 1


def test_recadastro_troca_a_foto_em_todas(portas):
    c = novo_celular()
    novo("M", "1", c)
    A.rede.sincronizar()
    b = novo("M", "1", c)
    A.rede.sincronizar()
    assert ids(portas["entrada"]) == ids(portas["m"]) == {A.facial_id(b["id"])}


def test_resposta_perdida_nao_duplica_nem_esquece(portas):
    """O aparelho gravou, mas a resposta se perdeu: atualiza em vez de falhar para sempre."""
    r = novo("M", "1")
    portas["m"].pessoas[A.facial_id(r["id"])] = b"velha"
    A.rede.sincronizar()
    assert portas["m"].pessoas[A.facial_id(r["id"])] != b"velha"


def test_foto_recusada_espera_e_mostra_no_painel(portas):
    portas["m"].recusar_foto = True
    novo("M", "1")
    A.rede.sincronizar()
    with A.conectar() as con:
        e = con.execute("SELECT * FROM envios WHERE leitor='m'").fetchone()
    assert "picture error" in e["erro"] and e["proxima"] > 0
    html = A.app.test_client().get("/admin", headers=ADMIN).get_data(as_text=True)
    assert "picture error" in html and "s3nha" not in html


def test_senha_errada_do_aparelho(portas):
    A.rede.leitor("m").facial.auth = ("admin", "x")
    assert A.app.test_client().get("/admin/leitor/m/testar", headers=ADMIN).status_code == 502
    assert A.app.test_client().get("/admin/leitor/f/testar", headers=ADMIN).get_json()["device_id"] == 77


def test_abrir_porta_so_pelo_painel(portas):
    assert A.app.test_client().post("/admin/leitor/m/abrir", headers=ADMIN).status_code == 403
    assert painel("/admin/leitor/m/abrir").status_code == 302 and portas["m"].aberturas == 1


def test_pagina_pergunta_banheiro_so_quando_ha_leitores(portas, monkeypatch):
    c = A.app.test_client()
    url = "/cadastro?c=" + A.codigo_qr()
    assert 'name="banheiro"' in c.get(url).get_data(as_text=True)
    monkeypatch.setattr(A.rede, "leitores", [])
    html = c.get(url).get_data(as_text=True)
    assert 'name="banheiro"' not in html and 'name="rede"' not in html


def test_exemplo_de_configuracao_carrega():
    assert [x.banheiro for x in R.carregar("leitores.exemplo.json")] == [None, "M", "F"]


# ---------- histórico / avisos das entradas da Unidade 1 ----------
from datetime import datetime, timedelta  # noqa: E402


def _acesso(ap, quando=None, uuid="pp", nome="", custom=0, verify=1, sim=95.0):
    ap.acessos.append({"Time": (quando or datetime.now(A.FUSO)).strftime("%Y-%m-%dT%H:%M:%S"),
                       "PersonUUID": uuid, "Name": nome, "CustomizeID": custom,
                       "VerifyStatus": verify, "Similarity": sim})


def _limpar_rede():
    with A.conectar() as con:
        con.execute("DELETE FROM entradas_rede")
        con.execute("DELETE FROM meta WHERE k LIKE 'entradas_rede_ok:%'")
        con.commit()


def _coletar():
    recebidos = []
    A.rede.coletar_entradas(lambda leitor, quando, nome, lib, sim: recebidos.append((leitor.id, nome, lib)))
    return recebidos


def test_primeira_coleta_so_grava_nao_avisa(portas):
    _limpar_rede()
    _acesso(portas["f"], nome="Maria")
    assert _coletar() == []  # na primeira vez não manda o histórico antigo
    with A.conectar() as con:
        n = con.execute("SELECT COUNT(*) FROM entradas_rede WHERE leitor='f'").fetchone()[0]
    assert n == 1


def test_coleta_avisa_so_as_novas_e_nao_duplica(portas):
    _limpar_rede()
    _acesso(portas["f"], uuid="a", nome="Maria", quando=datetime.now(A.FUSO) - timedelta(minutes=2))
    _coletar()  # primeira: silenciosa
    _acesso(portas["f"], uuid="b", nome="Joana")  # chega uma nova
    assert _coletar() == [("f", "Joana", 1)]
    assert _coletar() == []  # não repete a mesma entrada
    with A.conectar() as con:
        n = con.execute("SELECT COUNT(*) FROM entradas_rede WHERE leitor='f'").fetchone()[0]
    assert n == 2


def test_coleta_usa_o_nome_do_nosso_cadastro(portas):
    _limpar_rede()
    r = novo("F", "1")  # cria um cadastro nosso da Sala VIP
    _coletar()  # primeira: silenciosa
    _acesso(portas["f"], uuid="c", nome="NOME NO APARELHO", custom=A.facial_id(r["id"]))
    assert _coletar() == [("f", "Fulano", 1)]  # usa o nome do nosso cadastro, não o do aparelho


def test_acesso_negado_fica_no_historico_mas_nao_vai_ao_telegram(portas, monkeypatch):
    _limpar_rede()
    _coletar()
    _acesso(portas["f"], uuid="d", nome="Estranho", verify=0)
    # o coletor registra a entrada (liberado=0) e repassa ao app...
    assert _coletar() == [("f", "Estranho", 0)]
    with A.conectar() as con:
        lib = con.execute("SELECT liberado FROM entradas_rede WHERE pessoa='d'").fetchone()[0]
    assert lib == 0
    # ...mas o app só manda ao Telegram quando é entrada liberada (ou TELEGRAM_NEGADOS)
    enviados = []
    monkeypatch.setattr(A, "telegram", lambda *a, **k: enviados.append((a, k)) or True)
    monkeypatch.setattr(A, "TELEGRAM_NEGADOS", False)
    monkeypatch.setattr(A, "TELEGRAM_CHAT_U1", "-100123")  # grupo da Unidade 1 configurado
    A.aviso_rede(A.rede.leitor("f"), datetime.now(A.FUSO), "Estranho", 0, None)
    A.aviso_rede(A.rede.leitor("f"), datetime.now(A.FUSO), "Maria", 1, 95.0)
    assert len(enviados) == 1 and "Entrou" in enviados[0][0][0]


def test_sem_grupo_da_unidade1_nao_manda_para_o_da_unidade2(portas, monkeypatch):
    enviados = []
    monkeypatch.setattr(A, "telegram", lambda *a, **k: enviados.append((a, k)) or True)
    monkeypatch.setattr(A, "TELEGRAM_CHAT_U1", "")  # sem grupo próprio
    A.aviso_rede(A.rede.leitor("f"), datetime.now(A.FUSO), "Maria", 1, 95.0)
    assert enviados == []  # não cai no grupo da Unidade 2


def test_facial_so_leitura_nao_recebe_cadastro_mas_tira_revogado(portas):
    antigo = novo("M", "1")
    A.rede.sincronizar()
    fid = A.facial_id(antigo["id"])
    assert fid in ids(portas["entrada"])
    for x in A.rede.leitores:
        x.recebe = False
    html = A.app.test_client().get("/cadastro?c=" + A.codigo_qr()).get_data(as_text=True)
    assert 'name="banheiro"' not in html and 'name="rede"' not in html
    outro = novo("M", "2")
    A.rede.sincronizar()
    assert ids(portas["entrada"]) == {fid} and A.facial_id(outro["id"]) not in ids(portas["m"])
    with A.conectar() as con:
        con.execute("UPDATE cadastros SET status='revogado' WHERE id=?", (antigo["id"],))
    A.rede.sincronizar()
    assert ids(portas["entrada"]) == set()

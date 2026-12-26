"""Leva os cadastros da Sala VIP para os faciais de outras portas (Sala VIP e banheiros da Unidade 1).

Cada facial extra fica em leitores.json (fora do git, tem a senha dos aparelhos). A cada rodada, para cada
facial, comparamos quem DEVERIA estar nele com quem JÁ está (tabela envios) e corrigimos a diferença.
Assim, facial desligado ou internet fora se acertam sozinhos na rodada seguinte, inclusive para tirar
quem foi revogado. Um facial com problema não atrapalha os outros nem a Sala VIP.
"""
import json
import os
import threading
import time
from datetime import datetime, timedelta

from haiqing import HaiqingError, HaiqingFacial

BANHEIROS = {"M": "Masculino", "F": "Feminino"}
ESPERA_MAX = 3600  # cadastro recusado (foto ruim etc.): tenta de novo cada vez mais devagar, até 1 vez por hora

SCHEMA = """
CREATE TABLE IF NOT EXISTS envios (      -- quem está em cada facial extra
  leitor TEXT NOT NULL,
  cad_id INTEGER NOT NULL,
  no_facial INTEGER NOT NULL DEFAULT 0,  -- 1 = pode estar no aparelho
  erro TEXT,
  tentativas INTEGER NOT NULL DEFAULT 0,
  proxima INTEGER NOT NULL DEFAULT 0,    -- só tenta de novo depois deste momento (epoch)
  atualizado_em TEXT NOT NULL,
  PRIMARY KEY (leitor, cad_id)
);
CREATE TABLE IF NOT EXISTS entradas_rede (  -- quem passou em cada facial extra (histórico da Unidade 1)
  leitor TEXT NOT NULL,
  epoch INTEGER NOT NULL,
  quando TEXT NOT NULL,                      -- data/hora local, como o aparelho mostra
  pessoa TEXT NOT NULL,                      -- PersonUUID do aparelho (ou CustomizeID)
  nome TEXT,
  cad_id INTEGER,                            -- cadastro da Sala VIP, se for um dos nossos
  liberado INTEGER NOT NULL,                 -- 1 = reconhecido/entrou
  similaridade REAL,
  bruto TEXT,
  PRIMARY KEY (leitor, epoch, pessoa)
);
CREATE INDEX IF NOT EXISTS entradas_rede_epoch ON entradas_rede(epoch);
"""


class Leitor:
    def __init__(self, cfg):
        self.id = str(cfg["id"])
        self.nome = cfg.get("nome") or self.id
        self.banheiro = cfg.get("banheiro") or None  # M, F ou None (porta comum: todos entram)
        if self.banheiro not in (None, *BANHEIROS):
            raise ValueError(f"leitor {self.id}: banheiro deve ser M, F ou vazio")
        self.recebe = cfg.get("cadastros", True) is not False  # false = só lê as entradas, não manda cadastro novo
        self.id_base = cfg.get("id_base")  # None = mesma base da Sala VIP
        self.facial = HaiqingFacial(cfg["host"], cfg.get("usuario", "admin"), cfg.get("senha", ""), cfg.get("device_id"))


def carregar(caminho):
    if not os.path.exists(caminho):
        return []
    with open(caminho, encoding="utf-8") as f:
        leitores = [Leitor(c) for c in json.load(f)]
    if len({x.id for x in leitores}) != len(leitores):
        raise ValueError("leitores.json: há dois leitores com o mesmo id")
    return leitores


class Rede:
    def __init__(self, leitores, conectar, foto_path, id_base, log, fuso=None):
        self.leitores = leitores
        self.conectar, self.foto_path, self.id_base, self.log = conectar, foto_path, id_base, log
        self.fuso = fuso
        self._acordar = threading.Event()
        self._trava = threading.Lock()

    @property
    def tem_banheiro(self):
        return any(x.banheiro and x.recebe for x in self.leitores)

    @property
    def recebe_cadastros(self):
        return any(x.recebe for x in self.leitores)

    def leitor(self, id_):
        return next((x for x in self.leitores if x.id == id_), None)

    def avisar(self):
        """Algo mudou (cadastro novo, revogado...): sincroniza já, sem esperar o próximo minuto."""
        self._acordar.set()

    def _devem_estar(self, con, leitor):
        # 'erro' = aprovado, mas o facial da Sala VIP ainda não aceitou: não segura as outras portas
        sql = "SELECT id, nome FROM cadastros WHERE liberado_rede=1 AND status IN ('ativo','erro')"
        args = ()
        if leitor.banheiro:
            sql, args = sql + " AND banheiro=?", (leitor.banheiro,)
        return {r["id"]: r["nome"] for r in con.execute(sql + " ORDER BY id", args)}

    def _gravar(self, con, leitor, cad_id, no_facial, erro=None, tentativas=0):
        espera = min(60 * 2 ** (tentativas - 1), ESPERA_MAX) if tentativas else 0
        con.execute(
            "INSERT OR REPLACE INTO envios (leitor, cad_id, no_facial, erro, tentativas, proxima, atualizado_em) "
            "VALUES (?,?,?,?,?,?,?)",
            (leitor.id, cad_id, no_facial, erro, tentativas, int(time.time()) + espera,
             datetime.now().replace(microsecond=0).isoformat()))
        con.commit()

    def sincronizar(self):
        with self._trava:
            con = self.conectar()
            try:
                for x in self.leitores:
                    try:
                        self._sincronizar_leitor(con, x)
                    except Exception as e:  # um facial com problema não para os outros
                        self.log.warning("rede %s: %s", x.id, e)
            finally:
                con.close()

    def _sincronizar_leitor(self, con, x):
        devem = self._devem_estar(con, x)
        envios = {r["cad_id"]: r for r in con.execute("SELECT * FROM envios WHERE leitor=?", (x.id,))}
        base = self.id_base if x.id_base is None else int(x.id_base)
        agora = time.time()
        # 1º tira quem não deve mais entrar, depois põe os novos (recadastro: sai a foto velha, entra a nova)
        for cad_id, e in envios.items():
            if cad_id in devem:
                continue
            if e["no_facial"]:
                try:
                    x.facial.remove_user(base + cad_id)
                except HaiqingError as erro:
                    # sem espera crescente: quem foi revogado precisa sair assim que o aparelho voltar
                    con.execute("UPDATE envios SET erro=? WHERE leitor=? AND cad_id=?", (str(erro), x.id, cad_id))
                    con.commit()
                    continue
            con.execute("DELETE FROM envios WHERE leitor=? AND cad_id=?", (x.id, cad_id))
            con.commit()
        if not x.recebe:  # só leitura: quem já foi enviado fica (e sai se for revogado), mas ninguém novo entra
            return
        for cad_id, nome in devem.items():
            e = envios.get(cad_id)
            if e and ((e["no_facial"] and not e["erro"]) or e["proxima"] > agora):
                continue
            tentativas = (e["tentativas"] if e else 0) + 1
            try:
                with open(self.foto_path(cad_id), "rb") as f:
                    jpeg = f.read()
            except OSError:
                self._gravar(con, x, cad_id, e["no_facial"] if e else 0, "Foto não está mais no servidor", tentativas)
                continue
            # marca antes de enviar: se a resposta se perder, a pessoa pode ter ficado no aparelho
            self._gravar(con, x, cad_id, 1, "enviando", tentativas)
            try:
                x.facial.enroll(base + cad_id, nome, jpeg)
            except HaiqingError as erro:
                self._gravar(con, x, cad_id, 1, str(erro), tentativas)
                continue
            self._gravar(con, x, cad_id, 1)

    # ---------- histórico de quem passou (entradas da Unidade 1) ----------
    def coletar_entradas(self, enviar):
        """Lê os acessos novos de cada facial extra, grava no banco e chama enviar(leitor, quando, nome, liberado,
        similaridade) para cada novo. Na 1ª vez de cada facial só grava (não manda o histórico antigo)."""
        with self._trava:
            con = self.conectar()
            try:
                for x in self.leitores:
                    try:
                        self._coletar_leitor(con, x, enviar)
                    except Exception as e:  # um facial com problema não para os outros
                        self.log.warning("entradas rede %s: %s", x.id, e)
            finally:
                con.close()

    def _coletar_leitor(self, con, x, enviar):
        chave = "entradas_rede_ok:" + x.id
        primeira = con.execute("SELECT 1 FROM meta WHERE k=?", (chave,)).fetchone() is None
        ultimo = con.execute("SELECT MAX(epoch) FROM entradas_rede WHERE leitor=?", (x.id,)).fetchone()[0]
        agora = datetime.now(self.fuso)
        inicio = datetime.fromtimestamp(ultimo, self.fuso) - timedelta(minutes=5) if ultimo else agora - timedelta(days=1)
        begin = inicio.strftime("%Y-%m-%dT%H:%M:%S")
        fim = (agora + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S")
        base = self.id_base if x.id_base is None else int(x.id_base)
        novos = []
        for r in x.facial.access_records(begin, fim):
            txt = str(r.get("Time") or "")[:19]
            try:
                quando_dt = datetime.strptime(txt, "%Y-%m-%dT%H:%M:%S")
            except ValueError:
                continue
            epoch = int(quando_dt.replace(tzinfo=self.fuso).timestamp())
            pessoa = str(r.get("PersonUUID") or r.get("CustomizeID") or "")
            if con.execute("SELECT 1 FROM entradas_rede WHERE leitor=? AND epoch=? AND pessoa=?",
                           (x.id, epoch, pessoa)).fetchone():
                continue
            # o aparelho às vezes registra o mesmo rosto 2x em poucos segundos: conta como uma só passagem
            if con.execute("SELECT 1 FROM entradas_rede WHERE leitor=? AND pessoa=? AND ABS(epoch-?)<=90",
                           (x.id, pessoa, epoch)).fetchone():
                continue
            cust = r.get("CustomizeID")
            cad_id = int(cust) - base if isinstance(cust, int) and cust > base else None
            nome = (r.get("Name") or "").strip()
            if cad_id:
                c = con.execute("SELECT nome FROM cadastros WHERE id=?", (cad_id,)).fetchone()
                if c:
                    nome = c["nome"]
            liberado = 0 if str(r.get("VerifyStatus", "1")) == "0" else 1
            sim = r.get("Similarity")
            sim = float(sim) if isinstance(sim, (int, float)) else None
            con.execute(
                "INSERT OR IGNORE INTO entradas_rede (leitor, epoch, quando, pessoa, nome, cad_id, liberado, similaridade, bruto)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (x.id, epoch, quando_dt.strftime("%Y-%m-%d %H:%M:%S"), pessoa, nome, cad_id, liberado, sim, repr(r)[:1000]))
            novos.append((quando_dt, nome, liberado, sim))
        con.execute("INSERT OR IGNORE INTO meta (k, v) VALUES (?, ?)", (chave, datetime.now().replace(microsecond=0).isoformat()))
        con.commit()
        if primeira:
            return
        for quando_dt, nome, liberado, sim in sorted(novos):
            enviar(x, quando_dt, nome, liberado, sim)

    def coletar_rodar(self, enviar):
        while True:
            try:
                self.coletar_entradas(enviar)
            except Exception as e:  # nunca derrubar a thread
                self.log.warning("entradas rede: %s", e)
            time.sleep(20)

    def rodar(self):
        while True:
            self._acordar.clear()
            try:
                self.sincronizar()
            except Exception as e:  # nunca derrubar a thread
                self.log.warning("rede: %s", e)
            self._acordar.wait(60)

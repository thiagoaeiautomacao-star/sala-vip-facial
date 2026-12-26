"""Cliente HTTP para faciais Haiqing/HQVT (vendidos com várias marcas; o servidor web se identifica como "FaceGate").

Protocolo: POST http://IP/action/<Operação>, Basic auth, JSON {"operator": <Operação>, "info": {"DeviceID": ..., ...}}.
A resposta traz info.Result ("Ok"/"Fail") e info.Detail; "code" só vem em alguns firmwares (no Avicam RF-2002F5S não vem).
"""
import base64

import requests


class HaiqingError(Exception):
    pass


class HaiqingFacial:
    def __init__(self, host, user, password, device_id=None, timeout=10):
        self.base = f"http://{host}"
        self.auth = (user, password)
        self.device_id = device_id
        self.timeout = timeout

    # ---------- baixo nível ----------
    def _pedir(self, operacao, info=None, **extra):
        """Manda uma operação e devolve (deu_certo, resposta). Só levanta erro se o aparelho
        não respondeu, recusou a senha ou respondeu algo fora do protocolo."""
        corpo = {"operator": operacao, "info": info or {}, **extra}
        try:
            r = requests.post(f"{self.base}/action/{operacao}", json=corpo, auth=self.auth, timeout=self.timeout)
        except requests.RequestException as e:
            raise HaiqingError(f"Sem comunicação com o facial: {type(e).__name__}") from e
        if r.status_code in (401, 403):
            raise HaiqingError("Usuário/senha do facial recusados")
        if r.status_code >= 400:
            raise HaiqingError(f"Facial respondeu {r.status_code}")
        try:
            resp = r.json()
            codigo = int(resp.get("code", 200))
        except (ValueError, TypeError, AttributeError) as e:
            raise HaiqingError("Resposta do facial fora do esperado") from e
        dados = resp.get("info")
        falhou = isinstance(dados, dict) and str(dados.get("Result", "Ok")).lower() == "fail"
        return codigo == 200 and not falhou, resp

    @staticmethod
    def _motivo(resp):
        dados = resp.get("info")
        detalhe = dados.get("Detail") if isinstance(dados, dict) else None
        return str(detalhe or f"código {resp.get('code', '?')}")[:200]

    def _com_id(self, **campos):
        if self.device_id is None:
            self.device_id = self.info().get("DeviceID")
            if self.device_id is None:
                raise HaiqingError("O facial não informou o DeviceID")
        return {"DeviceID": self.device_id, **campos}

    # ---------- operações ----------
    def info(self):
        ok, resp = self._pedir("GetSysParam")
        if not ok:
            raise HaiqingError(f"Consulta recusada: {self._motivo(resp)}")
        return resp.get("info") or {}

    def existe(self, user_id):
        """True se o ID está cadastrado no aparelho."""
        ok, resp = self._pedir("SearchPerson", self._com_id(SearchType=0, SearchID=str(user_id), Picture=0))
        achado = resp.get("info")
        return ok and isinstance(achado, dict) and str(achado.get("CustomizeID", user_id)) == str(user_id)

    def enroll(self, user_id, name, jpeg_bytes):
        pessoa = self._com_id(IdType=0, CustomizeID=int(user_id), PersonUUID=str(user_id), PersonType=0,
                              Name=name[:32], CardType=0, Tempvalid=0, isCheckSimilarity=0)
        foto = "data:image/jpeg;base64," + base64.b64encode(jpeg_bytes).decode()
        ok, resp = self._pedir("AddPerson", pessoa, picinfo=foto)
        if ok:
            return
        if self.existe(user_id):  # já estava lá (um envio anterior que caiu no meio): atualiza a foto
            ok, resp = self._pedir("EditPerson", pessoa, picinfo=foto)
            if ok:
                return
        raise HaiqingError(f"Facial não aceitou o cadastro: {self._motivo(resp)}")

    def remove_user(self, user_id):
        ok, resp = self._pedir("DeletePerson", self._com_id(TotalNum=1, IdType=0, CustomizeID=[int(user_id)]))
        if not ok and self.existe(user_id):
            raise HaiqingError(f"Facial não removeu: {self._motivo(resp)}")

    def access_records(self, begin, end, person_type=0, pagina=50):
        """Lista os acessos (SearchControl) entre begin e end (texto 'AAAA-MM-DDTHH:MM:SS'),
        paginando até acabar. Devolve cada registro (um dict do SearchInfo)."""
        pos, lidos, total = 0, 0, None
        for _ in range(2000):  # trava de segurança contra laço infinito
            ok, resp = self._pedir("SearchControl", self._com_id(
                BeginTime=begin, EndTime=end, BeginNO=pos, RequestCount=pagina, PersonType=person_type))
            if not ok:
                raise HaiqingError(f"Consulta de acessos recusada: {self._motivo(resp)}")
            info = resp.get("info") if isinstance(resp.get("info"), dict) else {}
            lista = info.get("SearchInfo") or []
            if total is None:
                try:
                    total = int(info.get("ControlNum"))
                except (TypeError, ValueError):
                    total = None
            for r in lista:
                yield r
            lidos += len(lista)
            pos += len(lista) or pagina
            if not lista or len(lista) < pagina or (total is not None and lidos >= total):
                break

    def open_door(self):
        ok, resp = self._pedir("OpenDoor", self._com_id(Chn=0))
        if not ok:
            raise HaiqingError(f"Facial não abriu a porta: {self._motivo(resp)}")

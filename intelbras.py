"""Cliente HTTP para controladores faciais Intelbras (SS 3532 MF W e linha SS 35xx/55xx).

A Intelbras usa a API CGI (mesma família da Dahua) com autenticação Digest.
Endpoints usados:
  - /cgi-bin/AccessUser.cgi?action=insertMulti   -> cria/atualiza usuário (validade, portas)
  - /cgi-bin/AccessFace.cgi?action=insertMulti   -> envia a foto do rosto (JPEG em base64)
  - /cgi-bin/AccessUser.cgi?action=removeMulti   -> remove usuário (e a face junto)
  - /cgi-bin/accessControl.cgi?action=openDoor   -> abre a porta remotamente
  - /cgi-bin/magicBox.cgi?action=getSystemInfo   -> teste de conexão
"""
import base64
import json
from datetime import datetime

import requests
from requests.auth import HTTPDigestAuth


class IntelbrasError(Exception):
    pass


class IntelbrasFacial:
    def __init__(self, host, user, password, door_channel=1, timeout=10, scheme="http"):
        self.base = f"{scheme}://{host}"
        self.auth = HTTPDigestAuth(user, password)
        self.door_channel = int(door_channel)
        self.timeout = timeout

    # ---------- baixo nível ----------
    def _req(self, method, path, **kw):
        url = self.base + path
        try:
            r = requests.request(method, url, auth=self.auth, timeout=self.timeout, **kw)
        except requests.RequestException as e:
            raise IntelbrasError(f"Sem comunicação com o facial ({url}): {e}") from e
        if r.status_code == 401:
            raise IntelbrasError("Usuário/senha do facial recusados (401)")
        if r.status_code >= 400:
            raise IntelbrasError(f"Facial respondeu {r.status_code}: {r.text[:300]}")
        return r

    # ---------- operações ----------
    def info(self):
        r = self._req("GET", "/cgi-bin/magicBox.cgi?action=getSystemInfo")
        return dict(
            line.split("=", 1) for line in r.text.strip().splitlines() if "=" in line
        )

    def upsert_user(self, user_id, name, valid_from: datetime, valid_to: datetime):
        body = {
            "UserList": [
                {
                    "UserID": str(user_id),
                    "UserName": name[:32],
                    "UserType": 0,  # 0 = usuário comum
                    "Authority": 2,  # 2 = usuário comum (1 = administrador)
                    "Doors": [self.door_channel - 1],
                    "TimeSections": [255],  # 255 = sempre liberado dentro da validade
                    "ValidFrom": valid_from.strftime("%Y-%m-%d %H:%M:%S"),
                    "ValidTo": valid_to.strftime("%Y-%m-%d %H:%M:%S"),
                }
            ]
        }
        self._req(
            "POST",
            "/cgi-bin/AccessUser.cgi?action=insertMulti",
            data=json.dumps(body),
            headers={"Content-Type": "application/json"},
        )

    def upsert_face(self, user_id, jpeg_bytes: bytes):
        body = {
            "FaceList": [
                {
                    "UserID": str(user_id),
                    "PhotoData": [base64.b64encode(jpeg_bytes).decode()],
                }
            ]
        }
        # se já existir face, o insert falha em alguns firmwares: tenta update em seguida
        try:
            self._req(
                "POST",
                "/cgi-bin/AccessFace.cgi?action=insertMulti",
                data=json.dumps(body),
                headers={"Content-Type": "application/json"},
            )
        except IntelbrasError:
            self._req(
                "POST",
                "/cgi-bin/AccessFace.cgi?action=updateMulti",
                data=json.dumps(body),
                headers={"Content-Type": "application/json"},
            )

    def remove_user(self, user_id):
        uid = str(user_id)
        try:
            self._req("GET", f"/cgi-bin/AccessFace.cgi?action=removeMulti&UserIDList[0]={uid}")
        except IntelbrasError:
            pass
        self._req("GET", f"/cgi-bin/AccessUser.cgi?action=removeMulti&UserIDList[0]={uid}")

    def open_door(self):
        self._req(
            "GET",
            f"/cgi-bin/accessControl.cgi?action=openDoor&channel={self.door_channel}&Type=Remote",
        )

    def access_records(self, start_epoch, end_epoch, count=300):
        """Registros de acesso do facial (quem passou, liberado/negado), em ordem do aparelho.
        Cada item: dict com RecNo, CreateTime (epoch), UserID, CardName, Status (1 = liberado),
        Method (15 = face), Type (Entry/Exit), ErrorCode..."""
        r = self._req(
            "GET",
            "/cgi-bin/recordFinder.cgi?action=find&name=AccessControlCardRec"
            f"&StartTime={int(start_epoch)}&EndTime={int(end_epoch)}&count={int(count)}",
        )
        regs = {}
        for line in r.text.splitlines():
            if not line.startswith("records[") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            idx, campo = k[len("records["):].split("].", 1)
            regs.setdefault(int(idx), {})[campo] = v.strip()
        return [regs[i] for i in sorted(regs)]

    def enroll(self, user_id, name, jpeg_bytes, valid_from, valid_to):
        """Cadastro completo: usuário + face."""
        self.upsert_user(user_id, name, valid_from, valid_to)
        self.upsert_face(user_id, jpeg_bytes)

"""Facial Intelbras SIMULADO, para testar o servidor sem o aparelho.
Roda em http://localhost:8081 com Digest auth (admin / admin123).
Uso: python mock_facial.py   e no .env: FACIAL_HOST=localhost:8081  FACIAL_PASS=admin123
"""
import hashlib
import json
import os
import secrets

from flask import Flask, Response, request

app = Flask(__name__)
USER, PASS, REALM = "admin", "admin123", "Login to MOCK"
NONCE = secrets.token_hex(16)
usuarios, faces, log = {}, {}, []


def md5(s):
    return hashlib.md5(s.encode()).hexdigest()


@app.before_request
def digest():
    if request.path in ("/_estado", "/_entrar"):
        return None
    h = request.headers.get("Authorization", "")
    if h.startswith("Digest "):
        p = dict(
            (k.strip(), v.strip().strip('"'))
            for k, v in (x.split("=", 1) for x in h[7:].split(",") if "=" in x)
        )
        ha1 = md5(f"{USER}:{REALM}:{PASS}")
        ha2 = md5(f"{request.method}:{p.get('uri')}")
        esperado = md5(f"{ha1}:{p.get('nonce')}:{p.get('nc')}:{p.get('cnonce')}:{p.get('qop')}:{ha2}")
        if p.get("username") == USER and p.get("response") == esperado:
            return None
    return Response("401", 401, {"WWW-Authenticate": f'Digest realm="{REALM}", qop="auth", nonce="{NONCE}", opaque="x"'})


@app.get("/cgi-bin/magicBox.cgi")
def info():
    return "deviceType=SS 3532 MF W (SIMULADO)\nserialNumber=MOCK0001\n"


@app.post("/cgi-bin/AccessUser.cgi")
def user_insert():
    for u in json.loads(request.data)["UserList"]:
        usuarios[u["UserID"]] = u
        log.append(("user", u["UserID"], u["UserName"], u["ValidTo"]))
    return "OK"


@app.post("/cgi-bin/AccessFace.cgi")
def face_insert():
    for f in json.loads(request.data)["FaceList"]:
        if f["UserID"] not in usuarios:
            return Response("Error", 400)
        faces[f["UserID"]] = len(f["PhotoData"][0])
        log.append(("face", f["UserID"], len(f["PhotoData"][0])))
    return "OK"


@app.get("/cgi-bin/AccessUser.cgi")
@app.get("/cgi-bin/AccessFace.cgi")
def remove():
    uid = request.args.get("UserIDList[0]")
    usuarios.pop(uid, None) if "AccessUser" in request.path else faces.pop(uid, None)
    log.append(("remove", request.path, uid))
    return "OK"


@app.get("/cgi-bin/accessControl.cgi")
def open_door():
    import time
    log.append(("open", request.args.get("channel")))
    entradas.append({"RecNo": len(entradas) + 1, "CreateTime": int(time.time()), "UserID": "", "CardName": "",
                     "Status": 1, "Method": 41, "Type": "Entry", "ErrorCode": 0})
    return "OK"


entradas = []


@app.get("/_entrar")
def entrar():
    """Simula alguém passando no facial: /_entrar?uid=90001  (sem uid = rosto desconhecido)."""
    import time
    uid = request.args.get("uid", "")
    u = usuarios.get(uid)
    entradas.append({"RecNo": len(entradas) + 1, "CreateTime": int(time.time()), "UserID": uid,
                     "CardName": u["UserName"] if u else "", "Status": 1 if u else 0,
                     "Method": 15, "Type": "Entry", "ErrorCode": 0 if u else 16})
    return entradas[-1]


@app.get("/cgi-bin/recordFinder.cgi")
def records():
    ini, fim = int(request.args["StartTime"]), int(request.args["EndTime"])
    sel = [e for e in entradas if ini <= e["CreateTime"] <= fim][: int(request.args.get("count", 100))]
    out = [f"found={len(sel)}"]
    for i, e in enumerate(sel):
        out += [f"records[{i}].{k}={v}" for k, v in e.items()]
    return "\n".join(out) + "\n"


@app.get("/_estado")
def estado():
    return {"usuarios": usuarios, "faces": faces, "log": log}


if __name__ == "__main__":
    app.run(port=int(os.environ.get("MOCK_PORT", "8081")))

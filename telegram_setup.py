"""Liga o aviso no Telegram da Sala VIP, sem precisar mexer no .env na mão.

Uso (na VPS):  /opt/salavip/venv/bin/python /opt/salavip/telegram_setup.py

1. Cole o token do bot (criado no @BotFather). Ele não aparece na tela.
2. Mande qualquer mensagem para o bot (ou no grupo onde ele foi adicionado).
3. O script descobre a conversa, grava no .env, manda uma mensagem de teste
   e reinicia o serviço.
"""
import getpass
import os
import re
import subprocess
import sys
import time

import requests

ENV = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")


def grava(chave, valor):
    txt = open(ENV, encoding="utf-8").read() if os.path.exists(ENV) else ""
    linha = f"{chave}={valor}"
    if re.search(rf"^{chave}=.*$", txt, flags=re.M):
        txt = re.sub(rf"^{chave}=.*$", lambda _: linha, txt, flags=re.M)
    else:
        txt = txt.rstrip("\n") + "\n" + linha + "\n"
    with open(ENV, "w", encoding="utf-8") as f:
        f.write(txt)


def main():
    token = getpass.getpass("Cole o token do bot (não aparece na tela) e aperte Enter: ").strip()
    api = f"https://api.telegram.org/bot{token}"
    r = requests.get(f"{api}/getMe", timeout=15).json()
    if not r.get("ok"):
        sys.exit("Token recusado pelo Telegram. Confira no @BotFather e rode de novo.")
    bot = r["result"]["username"]
    print(f"\nBot @{bot} ok.")
    print(f"Agora mande qualquer mensagem para @{bot} no Telegram")
    print("(ou, num grupo, adicione o bot e mande /start@" + bot + " lá). Esperando até 3 minutos...")

    requests.get(f"{api}/deleteWebhook", timeout=15)
    fim = time.time() + 180
    offset = None
    chat = None
    while time.time() < fim and not chat:
        params = {"timeout": 20}
        if offset:
            params["offset"] = offset
        ups = requests.get(f"{api}/getUpdates", params=params, timeout=30).json().get("result", [])
        for u in ups:
            offset = u["update_id"] + 1
            m = u.get("message") or u.get("channel_post") or u.get("my_chat_member") or {}
            if m.get("chat"):
                chat = m["chat"]
    if not chat:
        sys.exit("Não chegou nenhuma mensagem. Rode de novo e mande a mensagem para o bot.")

    nome = chat.get("title") or chat.get("first_name") or str(chat["id"])
    grava("TELEGRAM_TOKEN", token)
    grava("TELEGRAM_CHAT_ID", str(chat["id"]))
    requests.post(f"{api}/sendMessage", data={"chat_id": chat["id"],
                  "text": "✅ Sala VIP conectada. Os avisos de entrada vão chegar aqui."}, timeout=15)
    print(f"\nPronto! Avisos vão para: {nome}")
    subprocess.run(["systemctl", "restart", "salavip"], check=False)
    print("Serviço reiniciado.")


if __name__ == "__main__":
    main()

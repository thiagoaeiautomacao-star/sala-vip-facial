# Sala VIP · cadastro por QR code no facial Intelbras SS 3532 MF W

## Como funciona

```
[QR code na porta] → celular abre /cadastro → nome + selfie + aceite LGPD
        ↓
[Servidor na rede da unidade] grava o cadastro (SQLite + foto)
        ↓  (automático, sem ninguém da recepção)
[Facial SS 3532 MF W] recebe usuário + foto + validade via API HTTP (Digest)
        ↓
Pessoa olha para o facial → porta abre (vitalício)
```

- **100% autônomo**: o cadastro vai direto para o facial. Se o facial estiver fora do ar, o servidor tenta de novo sozinho a cada minuto e a tela do celular avisa quando liberou.
- **Vitalício**: depois do primeiro cadastro o acesso não expira (`VALIDADE_HORAS=0`). Se quiser prazo, coloque as horas.
- **Recadastro**: se a mesma pessoa (mesmo celular ou CPF) se cadastrar de novo, a foto nova substitui a antiga no facial.
- **Painel `/admin`** (opcional, com senha): só para manutenção — ver cadastros, revogar alguém, abrir a porta, imprimir o QR code, testar o facial.
- **IDs**: os cadastros da sala VIP entram no facial a partir do ID 90001, para não misturar com quem já está cadastrado.

## Instalação (VPS Ubuntu + UniFi)

O facial fica na rede da unidade (192.168.6.x); a VPS alcança ele por uma **VPN WireGuard do UniFi**, sem expor o facial na internet.

1. **Na VPS** (terminal do hPanel, como root):
   ```bash
   curl -fsSL https://raw.githubusercontent.com/thiagoaeiautomacao-star/sala-vip-facial/main/install.sh | bash
   ```
   Instala tudo, cria https grátis em `https://IP-COM-TRACOS.sslip.io` e mostra a senha do `/admin`.
2. **No UniFi:** Settings → VPN → VPN Server → WireGuard → Add Client → baixe o `.conf`. Copie para a VPS e rode:
   ```bash
   salavip-vpn /root/vps-salavip.conf 192.168.6.0/24
   ```
3. **Facial:** `nano /opt/salavip/.env` → `FACIAL_HOST=192.168.6.157` e `FACIAL_PASS=...`, depois `systemctl restart salavip`.
4. Teste em `/admin/testar-facial`, imprima `/admin/qrcode` e cole na porta.

Rodar o comando do passo 1 de novo atualiza o sistema sem perder cadastros.

### No facial (interface web dele)
- Não tem senha de fábrica: no primeiro acesso (pela tela do aparelho ou pelo navegador no IP dele) ele pede para criar a senha do usuário `admin`. IP de fábrica dos controladores Intelbras: `192.168.1.201`.
- Anote o IP (Menu → Rede) e deixe IP fixo.
- Usuário/senha de admin do facial vão no `.env`.
- Confirme que a porta está no canal 1 e o relé configurado como "fechadura".

## Testar sem o aparelho

```bash
python mock_facial.py                                    # facial simulado em :8081
FACIAL_HOST=localhost:8081 FACIAL_PASS=admin123 python app.py
# estado do facial simulado: http://localhost:8081/_estado
```

## Endpoints do facial usados (API CGI Intelbras, Digest auth)

| Ação | Chamada |
|---|---|
| Criar usuário com validade | `POST /cgi-bin/AccessUser.cgi?action=insertMulti` (JSON `UserList`, `ValidFrom`/`ValidTo`) |
| Enviar foto do rosto | `POST /cgi-bin/AccessFace.cgi?action=insertMulti` (JSON `FaceList`, JPEG base64 ≤ 100 KB) |
| Remover | `GET /cgi-bin/AccessUser.cgi?action=removeMulti&UserIDList[0]=ID` |
| Abrir porta | `GET /cgi-bin/accessControl.cgi?action=openDoor&channel=1` |
| Teste | `GET /cgi-bin/magicBox.cgi?action=getSystemInfo` |

> ⚠️ Testado contra o facial simulado. No aparelho real, se o firmware for antigo e recusar `AccessUser/AccessFace`, a alternativa é `recordUpdater.cgi` + `FaceInfoManager.cgi` (ajuste em `intelbras.py`). Mantenha o firmware atualizado.

## LGPD
A foto é dado biométrico (sensível). A página pede consentimento explícito, a foto fica só no servidor da unidade e no facial, e o botão **Revogar** apaga do aparelho. Defina por quanto tempo guardar as fotos em `fotos/`.

## Registro de entradas e aviso no Telegram

- O servidor busca no facial, a cada 20 s, quem passou (liberado ou negado) e guarda no banco: veja em `/admin/entradas` ou baixe a planilha em `/admin/entradas.csv`.
- Para receber cada entrada (com nome, celular, hora e a selfie do cadastro) e cada cadastro novo no Telegram:
  1. No Telegram, fale com **@BotFather** → `/newbot` → copie o token.
  2. Na VPS: `/opt/salavip/venv/bin/python /opt/salavip/telegram_setup.py`, cole o token e mande uma mensagem ao bot (ou `/start@seu_bot` num grupo com o bot).
- `TELEGRAM_NEGADOS=1` no `.env` avisa também tentativas negadas.
- Todo dia às 23h (BACKUP_HORA) chega no Telegram um ZIP com o banco, as planilhas de cadastros e entradas e as selfies. Botão "Backup agora" em `/admin/entradas`.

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

## Onde o servidor roda

O facial fica na rede local da unidade, então o servidor precisa **enxergar o IP do facial**:

1. **Recomendado:** um mini PC / Raspberry Pi / o PC da recepção na rede da Unidade 2 RP rodando este servidor, e um **Cloudflare Tunnel** (grátis) publicando só a página de cadastro num endereço https (ex.: `salavip.seudominio.com.br`). O celular da pessoa pode estar no 4G.
2. Servidor na nuvem + VPN até a unidade (mais trabalhoso).

> A câmera do celular (selfie) só abre em página **https**, por isso o túnel/domínio.

## Instalação

```bash
pip install -r requirements.txt
cp .env.example .env       # e preencha IP/senha do facial, ADMIN_PASS, PUBLIC_URL
python app.py              # sobe em http://0.0.0.0:8080
```

1. Abra `http://IP-DO-SERVIDOR:8080/admin/testar-facial` → deve mostrar o modelo e número de série do facial.
2. Abra `/admin/qrcode`, imprima e cole na porta.
3. Faça um cadastro de teste pelo celular e aprove em `/admin`.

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

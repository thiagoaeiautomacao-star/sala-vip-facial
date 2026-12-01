#!/bin/bash
# Uso (na VPS, como root):
#   curl -fsSL https://raw.githubusercontent.com/thiagoaeiautomacao-star/sala-vip-facial/main/install.sh | bash
# Rodar de novo atualiza o sistema (mantém .env, cadastros e fotos).
# ===== Instalador Sala VIP (VPS Ubuntu) =====
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Rode como root"; exit 1; }
APP=/opt/salavip
IP=$(curl -4 -s https://api.ipify.org || hostname -I | awk '{print $1}')
DOMINIO=${DOMINIO:-vip.$(echo "$IP" | tr . -).sslip.io}
PORTA_APP=${PORTA_APP:-8095}
if ss -ltn | grep -q ":$PORTA_APP "; then [ "$(systemctl is-active salavip)" = active ] || { echo "Porta $PORTA_APP ocupada por outro programa. Rode com PORTA_APP=outra"; exit 1; }; fi

echo ">> Instalando pacotes"
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a
apt-get update -qq
apt-get install -y -qq python3-venv wireguard-tools caddy git >/dev/null

echo ">> Baixando o sistema para $APP"
if [ -d $APP/.git ]; then git -C $APP pull -q; else git clone -q https://github.com/thiagoaeiautomacao-star/sala-vip-facial.git $APP; fi
python3 -m venv $APP/venv
$APP/venv/bin/pip install -q -r $APP/requirements.txt

if [ ! -f $APP/.env ]; then
  ADMIN=$(openssl rand -hex 8)
  cp $APP/.env.example $APP/.env
  sed -i "s#^PUBLIC_URL=.*#PUBLIC_URL=https://$DOMINIO#; s#^ADMIN_PASS=.*#ADMIN_PASS=$ADMIN#; s#^PORT=.*#PORT=$PORTA_APP#" $APP/.env
  echo ">> Senha do painel /admin: $ADMIN   (guarde; está em $APP/.env)"
fi
sed -i "s#^PUBLIC_URL=.*#PUBLIC_URL=https://$DOMINIO#; s#^PORT=.*#PORT=$PORTA_APP#" $APP/.env
chmod 600 $APP/.env

cat > /etc/systemd/system/salavip.service <<UNIT
[Unit]
Description=Sala VIP - cadastro facial
After=network-online.target
[Service]
WorkingDirectory=$APP
ExecStart=$APP/venv/bin/waitress-serve --listen=127.0.0.1:$PORTA_APP --threads=8 app:app
Restart=always
[Install]
WantedBy=multi-user.target
UNIT

# NÃO sobrescreve o Caddyfile: cria um arquivo próprio e só adiciona um "import"
[ -f /etc/caddy/Caddyfile ] && [ ! -e /etc/caddy/Caddyfile.bak-antes-salavip ] && cp /etc/caddy/Caddyfile /etc/caddy/Caddyfile.bak-antes-salavip
cat > /etc/caddy/salavip.caddy <<CADDY
$DOMINIO {
    reverse_proxy 127.0.0.1:$PORTA_APP
}
CADDY
grep -q 'import /etc/caddy/salavip.caddy' /etc/caddy/Caddyfile 2>/dev/null || printf '\nimport /etc/caddy/salavip.caddy\n' >> /etc/caddy/Caddyfile

# helper da VPN: salavip-vpn /caminho/arquivo-do-unifi.conf 192.168.1.0/24
cat > /usr/local/bin/salavip-vpn <<'VPN'
#!/bin/bash
# Instala a VPN WireGuard do UniFi SÓ para a rede da unidade (não desvia o resto do tráfego da VPS)
set -e
CONF="$1"; REDE="$2"
[ -f "$CONF" ] && [ -n "$REDE" ] || { echo "uso: salavip-vpn arquivo.conf 192.168.1.0/24"; exit 1; }
sed -e "s#^AllowedIPs.*#AllowedIPs = $REDE#" -e '/^DNS/d' "$CONF" > /etc/wireguard/unifi.conf
grep -q PersistentKeepalive /etc/wireguard/unifi.conf || sed -i '/^\[Peer\]/a PersistentKeepalive = 25' /etc/wireguard/unifi.conf
chmod 600 /etc/wireguard/unifi.conf
systemctl enable --now wg-quick@unifi
systemctl restart wg-quick@unifi
sleep 3; wg show unifi | grep -E "handshake|transfer" || true
echo "VPN ok. Teste: ping -c2 IP-DO-FACIAL"
VPN
chmod +x /usr/local/bin/salavip-vpn

if command -v ufw >/dev/null && ufw status | grep -q active; then ufw allow 80/tcp; ufw allow 443/tcp; fi
systemctl daemon-reload
systemctl enable --now salavip
caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null && systemctl reload caddy || { echo 'ERRO na config do Caddy - nada foi recarregado'; exit 1; }
systemctl restart salavip
sleep 3
echo
echo "============================================================"
echo " Página de cadastro: https://$DOMINIO/cadastro"
echo " Painel (opcional):  https://$DOMINIO/admin   (usuário: qualquer, senha acima)"
if grep -q "^FACIAL_PASS=senha_do_facial" "$APP/.env"; then
  echo " Faltam: 1) VPN até a rede da unidade (o PC precisa ver o IP do facial)"
  echo "         2) IP e senha do facial em $APP/.env e: systemctl restart salavip"
fi
echo "============================================================"

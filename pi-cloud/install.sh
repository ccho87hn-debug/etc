#!/usr/bin/env bash
# 사용법: sudo bash install.sh /mnt/ssd/cloud
# 다시 실행하면 앱이 업데이트되고 비밀번호와 용량 한도를 새로 정한다. 저장한 파일은 그대로 남는다.
set -euo pipefail

[ "$(id -u)" = 0 ] || { echo "sudo로 실행해줘"; exit 1; }
[ $# = 1 ] || { echo "사용법: sudo bash install.sh <저장할 폴더>"; exit 1; }
DATA=$(realpath -m "$1")
[[ "$DATA" != *[[:space:]%\"\\]* ]] || { echo "저장 폴더 경로에 공백이나 특수문자가 없어야 해"; exit 1; }
[ "$DATA" != / ] || { echo "최상위 폴더는 쓸 수 없어"; exit 1; }
RUN_USER=${SUDO_USER:-}
[ -n "$RUN_USER" ] && [ "$RUN_USER" != root ] || { echo "일반 계정에서 sudo로 실행해줘"; exit 1; }
SRC=$(cd "$(dirname "$0")" && pwd)

# /mnt, /media 아래인데 마운트가 안 됐으면 SD카드에 저장되므로 막는다
case "$DATA" in /mnt/*|/media/*)
  P=$DATA; while [ ! -e "$P" ]; do P=$(dirname "$P"); done
  [ "$(stat -c %d "$P")" != "$(stat -c %d /)" ] || { echo "$DATA 에 SSD가 마운트되지 않았어. 먼저 연결해줘"; exit 1; }
esac

install -d /opt/pi-cloud/static
install -m 644 "$SRC/server.py" /opt/pi-cloud/
install -m 644 "$SRC"/static/* /opt/pi-cloud/static/
install -d -o "$RUN_USER" -m 700 /etc/pi-cloud
[ -d "$DATA" ] || install -d -o "$RUN_USER" -m 700 "$DATA"
sudo -u "$RUN_USER" python3 /opt/pi-cloud/server.py --config /etc/pi-cloud/config.json setup --data "$DATA"

# 포트를 바꿔 쓰고 있었다면 그대로 유지한다
PORT=$(sed -n 's/^ExecStart=.*--port \([0-9]\+\).*/\1/p' /etc/systemd/system/pi-cloud.service 2>/dev/null || true)
PORT=${PORT:-8080}

cat > /etc/systemd/system/pi-cloud.service <<UNIT
[Unit]
Description=Pi Cloud
After=network.target

[Service]
User=$RUN_USER
ExecStart=/usr/bin/python3 /opt/pi-cloud/server.py --config /etc/pi-cloud/config.json run --port $PORT
Restart=on-failure
RestartSec=5
NoNewPrivileges=yes
ProtectSystem=full
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
UNIT
cat > /usr/local/bin/pi-cloud <<'CMD'
#!/bin/sh
exec /usr/bin/python3 /opt/pi-cloud/server.py --config /etc/pi-cloud/config.json "$@"
CMD
chmod 755 /usr/local/bin/pi-cloud
systemctl daemon-reload
systemctl enable pi-cloud
systemctl restart pi-cloud
echo "끝! 같은 와이파이에 연결된 노트북 브라우저로 접속해봐:"
echo "  http://$(hostname).local:$PORT"
for ip in $(hostname -I); do [[ $ip == *:* ]] || echo "  http://$ip:$PORT"; done

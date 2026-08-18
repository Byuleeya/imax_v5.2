#!/usr/bin/env bash
set -Eeuo pipefail

log() {
  echo "[startup] $*"
}

fail() {
  echo "[startup][FATAL] $*" >&2
  exit 1
}

trap 'echo "[startup][FATAL] command failed at line $LINENO: $BASH_COMMAND" >&2' ERR

export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/tmp/runtime}"
export DISPLAY="${DISPLAY:-:99}"

REMOTE_USER="${REMOTE_USER:-viewer}"
REMOTE_PASSWORD="${REMOTE_PASSWORD:-change-this-password}"
PORT="${PORT:-8080}"

log "v5.2 XFIX entrypoint reached"
log "preparing directories"

mkdir -p "$XDG_RUNTIME_DIR" /data/cgv-profile /data/screenshots /tmp/novnc /tmp/.X11-unix
chmod 1777 /tmp/.X11-unix || true

command -v Xvfb >/dev/null 2>&1 || fail "Xvfb not installed"
command -v x11vnc >/dev/null 2>&1 || fail "x11vnc not installed"
command -v websockify >/dev/null 2>&1 || fail "websockify not installed"
command -v nginx >/dev/null 2>&1 || fail "nginx not installed"
command -v chromium >/dev/null 2>&1 || fail "chromium not installed"
command -v python >/dev/null 2>&1 || fail "python not installed"

log "creating noVNC basic-auth file"
htpasswd -bc /tmp/novnc.htpasswd "$REMOTE_USER" "$REMOTE_PASSWORD" >/dev/null 2>&1

log "writing nginx config on port ${PORT}"
cat >/etc/nginx/sites-enabled/default <<EOF
server {
    listen ${PORT};
    server_name _;

    auth_basic "CGV Remote Browser";
    auth_basic_user_file /tmp/novnc.htpasswd;

    location /websockify {
        proxy_pass http://127.0.0.1:6080;
        proxy_http_version 1.1;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_read_timeout 86400;
        proxy_send_timeout 86400;
    }

    location / {
        root /usr/share/novnc;
        index vnc.html;
        try_files \$uri \$uri/ /vnc.html;
    }
}
EOF

# Remove stale display lock/socket from a previously killed container process.
DISPLAY_NUM="${DISPLAY#:}"
DISPLAY_NUM="${DISPLAY_NUM%%.*}"
rm -f "/tmp/.X${DISPLAY_NUM}-lock" "/tmp/.X11-unix/X${DISPLAY_NUM}" || true

log "starting Xvfb on DISPLAY=${DISPLAY}"
Xvfb "$DISPLAY" \
    -screen 0 1600x1000x24 \
    -ac \
    -nolisten tcp \
    >/tmp/xvfb.log 2>&1 &
XVFB_PID=$!

log "waiting for X server socket"
READY=0
for i in $(seq 1 100); do
    if ! kill -0 "$XVFB_PID" 2>/dev/null; then
        log "Xvfb exited before becoming ready"
        cat /tmp/xvfb.log >&2 || true
        fail "Xvfb startup failed"
    fi

    if [ -S "/tmp/.X11-unix/X${DISPLAY_NUM}" ]; then
        READY=1
        break
    fi
    sleep 0.1
done

if [ "$READY" -ne 1 ]; then
    log "Xvfb did not become ready within 10 seconds"
    cat /tmp/xvfb.log >&2 || true
    fail "X server socket was not created"
fi

log "Xvfb ready: DISPLAY=${DISPLAY}, pid=${XVFB_PID}"

log "starting x11vnc"
x11vnc \
    -display "$DISPLAY" \
    -forever \
    -shared \
    -noxdamage \
    -rfbport 5900 \
    -localhost \
    -nopw \
    >/tmp/x11vnc.log 2>&1 &
X11VNC_PID=$!

sleep 0.3
if ! kill -0 "$X11VNC_PID" 2>/dev/null; then
    cat /tmp/x11vnc.log >&2 || true
    fail "x11vnc failed to start"
fi
log "x11vnc ready: pid=${X11VNC_PID}"

log "starting websockify"
websockify 6080 localhost:5900 >/tmp/websockify.log 2>&1 &
WEBSOCKIFY_PID=$!

sleep 0.3
if ! kill -0 "$WEBSOCKIFY_PID" 2>/dev/null; then
    cat /tmp/websockify.log >&2 || true
    fail "websockify failed to start"
fi
log "websockify ready: pid=${WEBSOCKIFY_PID}"

log "starting nginx"
nginx
log "nginx ready"

log "launching app.py with DISPLAY=${DISPLAY}"
exec python /app/app.py

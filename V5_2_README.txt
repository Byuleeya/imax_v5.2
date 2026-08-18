V5.2 XFIX - Railway 배포
========================

이번 버전은 v5.1에서 멈췄던 xvfb-run wrapper를 사용하지 않습니다.

실행 순서:
1. start.sh 시작
2. Xvfb 직접 실행
3. X socket 생성 확인
4. x11vnc 시작
5. websockify 시작
6. nginx 시작
7. app.py 시작
8. Chromium 시작
9. CGV 로그인 확인
10. 감시 시작

GitHub에서 반드시 교체:
- app.py
- Dockerfile
- start.sh
- railway.json
- requirements.txt

Railway Start Command:
  /app/start.sh

정상 Deploy Logs:
[startup] v5.2 XFIX entrypoint reached
[startup] preparing directories
[startup] creating noVNC basic-auth file
[startup] writing nginx config on port ...
[startup] starting Xvfb on DISPLAY=:99
[startup] waiting for X server socket
[startup] Xvfb ready: DISPLAY=:99, pid=...
[startup] starting x11vnc
[startup] x11vnc ready: pid=...
[startup] starting websockify
[startup] websockify ready: pid=...
[startup] starting nginx
[startup] nginx ready
[startup] launching app.py with DISPLAY=:99

어느 줄에서 멈추든 그 줄을 보내면 바로 원인을 특정할 수 있습니다.

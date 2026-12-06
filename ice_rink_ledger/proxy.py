#!/usr/bin/env python3
"""可开关的 TCP 转发代理：真实断开/恢复门岗到中心的链路。

门岗的 ``--center`` 指向代理监听地址而不是中心直连地址；代理关闭时立即
挂断新连接，门岗的 sync/upload 就会得到真实的连接错误（CENTER_UNREACHABLE），
而门岗本地的放行/离场/封存不受影响。

用法：
    python3 -I proxy.py --listen 9001 --target 127.0.0.1:8080 --control 9101

控制：
    POST http://127.0.0.1:9101/down   # 断开（模拟断网）
    POST http://127.0.0.1:9101/up     # 恢复
    GET  http://127.0.0.1:9101/state  # {"up": true/false}
"""

from __future__ import annotations

import argparse
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

STATE = {"up": True}


def _pipe(src: socket.socket, dst: socket.socket) -> None:
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def _handle(client: socket.socket, target: tuple[str, int]) -> None:
    if not STATE["up"]:
        client.close()
        return
    try:
        upstream = socket.create_connection(target, timeout=5)
    except OSError:
        client.close()
        return
    threading.Thread(target=_pipe, args=(client, upstream), daemon=True).start()
    _pipe(upstream, client)
    for sock in (client, upstream):
        try:
            sock.close()
        except OSError:
            pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Togglable TCP proxy (link cut simulator)")
    parser.add_argument("--listen", type=int, required=True, help="listen port")
    parser.add_argument("--target", required=True, help="target host:port")
    parser.add_argument("--control", type=int, required=True, help="control HTTP port")
    args = parser.parse_args()
    host, _, port = args.target.partition(":")
    target = (host, int(port))

    class ControlHandler(BaseHTTPRequestHandler):
        def _send(self, obj: dict) -> None:
            body = json.dumps(obj).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            if self.path == "/up":
                STATE["up"] = True
            elif self.path == "/down":
                STATE["up"] = False
            self._send({"up": STATE["up"]})

        def do_GET(self) -> None:  # noqa: N802
            self._send({"up": STATE["up"]})

        def log_message(self, *args) -> None:
            pass

    control = HTTPServer(("127.0.0.1", args.control), ControlHandler)
    threading.Thread(target=control.serve_forever, daemon=True).start()

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", args.listen))
    server.listen(64)
    print(
        f"[proxy] 127.0.0.1:{args.listen} -> {args.target} "
        f"(control http://127.0.0.1:{args.control})",
        flush=True,
    )
    try:
        while True:
            client, _ = server.accept()
            threading.Thread(target=_handle, args=(client, target), daemon=True).start()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

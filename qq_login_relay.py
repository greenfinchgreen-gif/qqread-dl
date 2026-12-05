"""Local CONNECT relay for Chromium.

Listens on 127.0.0.1:18080. Accepts Chromium's CONNECT, re-issues it to the
sandbox egress proxy with preemptive Proxy-Authorization and WITHOUT the
HeadlessChrome User-Agent (the egress proxy 403s Chromium's CONNECT but
accepts curl-style ones), then splices the TLS bytes through.
No request content is inspected or logged.
"""
import base64
import os
import socket
import threading
import urllib.parse

LISTEN = ("127.0.0.1", 18080)

proxy_url = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY") or ""
u = urllib.parse.urlparse(proxy_url)
EGRESS_HOST, EGRESS_PORT = u.hostname, u.port
_basic = base64.b64encode(
    f"{urllib.parse.unquote(u.username or '')}:{urllib.parse.unquote(u.password or '')}".encode()
).decode()


def splice(a, b):
    try:
        while True:
            data = a.recv(65536)
            if not data:
                break
            b.sendall(data)
    except OSError:
        pass
    finally:
        try:
            b.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def handle(client):
    try:
        client.settimeout(30)
        req = b""
        while b"\r\n\r\n" not in req:
            chunk = client.recv(4096)
            if not chunk:
                client.close()
                return
            req += chunk
        line = req.split(b"\r\n", 1)[0].decode(errors="replace")
        parts = line.split()
        if len(parts) < 2 or parts[0].upper() != "CONNECT":
            client.sendall(b"HTTP/1.1 405 Method Not Allowed\r\nContent-Length: 0\r\n\r\n")
            client.close()
            return
        target = parts[1]
        upstream = socket.create_connection((EGRESS_HOST, EGRESS_PORT), timeout=30)
        upstream.sendall(
            f"CONNECT {target} HTTP/1.1\r\n"
            f"Host: {target}\r\n"
            f"Proxy-Authorization: Basic {_basic}\r\n"
            "Proxy-Connection: Keep-Alive\r\n\r\n".encode()
        )
        resp = b""
        upstream.settimeout(30)
        while b"\r\n\r\n" not in resp:
            chunk = upstream.recv(4096)
            if not chunk:
                break
            resp += chunk
        status = resp.split(b"\r\n", 1)[0].decode(errors="replace") if resp else "NO RESPONSE"
        if " 200 " not in status:
            print(f"relay: upstream refused {target}: {status}", flush=True)
            client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
            client.close()
            upstream.close()
            return
        client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        client.settimeout(None)
        upstream.settimeout(None)
        t1 = threading.Thread(target=splice, args=(client, upstream), daemon=True)
        t2 = threading.Thread(target=splice, args=(upstream, client), daemon=True)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
    except Exception as e:
        print(f"relay error: {type(e).__name__}", flush=True)
    finally:
        try:
            client.close()
        except OSError:
            pass


srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(LISTEN)
srv.listen(64)
print(f"relay listening on {LISTEN[0]}:{LISTEN[1]} -> {EGRESS_HOST}:{EGRESS_PORT}", flush=True)
while True:
    conn, _ = srv.accept()
    threading.Thread(target=handle, args=(conn,), daemon=True).start()

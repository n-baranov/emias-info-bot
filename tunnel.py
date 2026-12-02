#!/usr/bin/env python3
"""Поднимает SSH-SOCKS-туннель к российскому серверу (для доступа к ЕМИАС).

Параметры берутся из config.json -> "tunnel". Используется, когда сервер бота
находится за границей и его IP блокируется порталом ЕМИАС: все запросы к
emias.info идут через SSH-туннель к российскому серверу.
"""
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def main():
    cfg_path = os.path.join(HERE, "config.json")
    if not os.path.exists(cfg_path):
        print("нет config.json — туннель не настроен")
        return 0
    with open(cfg_path, encoding="utf-8") as f:
        cfg = json.load(f)
    t = cfg.get("tunnel") or {}
    host = t.get("host")
    user = t.get("user")
    port = int(t.get("port", 22))
    local = int(t.get("local_port", 1080))
    if not host or not user:
        print("туннель не настроен (config.json -> tunnel.host/user)")
        return 0

    r = subprocess.run(["pgrep", "-f", f"ssh -N -D 127.0.0.1:{local}"], capture_output=True)
    if r.returncode == 0:
        print("туннель уже работает")
        return 0

    log = open("/tmp/socks-tunnel.log", "a")
    subprocess.Popen(
        ["ssh", "-N", "-D", f"127.0.0.1:{local}", "-p", str(port),
         "-o", "ExitOnForwardFailure=yes",
         "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3",
         f"{user}@{host}"],
        stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
    )
    print(f"туннель запущен: 127.0.0.1:{local} -> {user}@{host}:{port}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

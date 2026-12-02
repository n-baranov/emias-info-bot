#!/bin/bash
# SSH-SOCKS-туннель к российскому серверу (параметры в config.json -> tunnel).
cd "$(dirname "$0")"
.venv/bin/python tunnel.py

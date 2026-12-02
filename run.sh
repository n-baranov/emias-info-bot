#!/bin/bash
# Запуск бота (обеспечивает туннель + сам бот, PID в bot.pid)
cd "$(dirname "$0")"

# туннель к российскому Mac mini (если ещё не поднят)
./tunnel.sh >/dev/null 2>&1 || true

if [ -f bot.pid ] && kill -0 "$(cat bot.pid)" 2>/dev/null; then
  echo "bot already running pid=$(cat bot.pid)"
  exit 0
fi

nohup .venv/bin/python main.py > bot.log 2>&1 &
echo $! > bot.pid
echo "bot started pid=$(cat bot.pid)"

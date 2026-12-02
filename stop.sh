#!/bin/bash
# Остановка бота по PID-файлу
cd "$(dirname "$0")"
if [ -f bot.pid ]; then
  kill "$(cat bot.pid)" 2>/dev/null
  rm -f bot.pid
  echo "bot stopped"
else
  echo "no bot.pid"
fi

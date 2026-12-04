#!/bin/bash
# Запуск бота в tmux с авторестартом (рекомендуемый способ для постоянной работы).
# Лог: tail -f bot.log    |    Остановка: tmux kill-session -t emias-bot
cd "$(dirname "$0")"
DIR="$(pwd)"

# туннель к российскому Mac mini
./tunnel.sh >/dev/null 2>&1 || true

# виртуальный дисплей Xvfb (для headed-входа в mos.ru)
pgrep -f "Xvfb :99" >/dev/null 2>&1 || nohup Xvfb :99 -screen 0 1280x800x24 -ac >/tmp/xvfb.log 2>&1 &

tmux kill-session -t emias-bot 2>/dev/null
tmux new-session -d -s emias-bot \
  "cd '$DIR' && while true; do .venv/bin/python main.py >> bot.log 2>&1; echo '--- bot exited, restart in 5s ---' >> bot.log; sleep 5; done"
echo "bot started in tmux session 'emias-bot' (log: bot.log)"

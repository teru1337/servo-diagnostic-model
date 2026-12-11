#!/bin/bash
set -u
base='/home/test/Desktop/servo-combined'
work='/home/test/Документы/ChatGPT/Статья по предективке привода'
kit="$work/NIRS-D1-250ms-pilot-v1"
pilot="$work/NIRS-D1-250ms-collector"
output="$base/lab_data/nirs-d1-250ms-live-2026-12-01"
here=$(dirname -- "$0")
finish() {
    printf '%s\n' "$1" > "$here/result"
    printf '\nКод завершения: %s. Enter закрывает окно.\n' "$1"
    read -r
    exit "$1"
}
cd "$pilot" || exit 1
printf 'Пилот D1, ожидание 250 мс. Сначала инвентаризация eth1, eth0 и eth3 без команд движения.\n'
sudo -- "$base/.venv/bin/python" -B -m tools.run_nirs_stand probe 2>&1 | tee "$here/inventory.log"
status=${PIPESTATUS[0]}
if ((status != 0)); then finish "$status"; fi
printf '\nD1 по схеме подключён к eth0. Пилот запишет четыре сессии по минуте с реверсами ±300 об/мин.\n'
printf 'Применяется отдельная копия сборщика, время измеряется до внутренней очереди.\n'
printf 'Запускайте только у готового стенда. Ctrl+C запрашивает штатную остановку привода.\n\n'
read -r -p 'Введите СТАРТ после проверки D1 на eth0 и готовности стенда: ' ready
if [[ "$ready" != СТАРТ ]]; then finish 130; fi
date --iso-8601=seconds > "$here/motion-start"
sudo -- "$base/.venv/bin/python" -u -B -m tools.run_nirs_d1_publications \
    --kit "$kit" --output "$output" --max-close-to-final-ms 300 --allow-motion 2>&1 | tee "$here/pilot.log"
finish "${PIPESTATUS[0]}"

#!/bin/bash
set -u
base='/home/test/Desktop/servo-combined'
pilot=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
study=$(dirname -- "$pilot")
kit="$study/NIRS-D1-250ms-integration-v1"
python="$base/.venv/bin/python"
export PYTHONPATH="$base/lab_data/nirs-stand-confirmation-2026-11-23/numpy-2.3.5"
finish() {
    printf '\nКод завершения: %s. Enter закрывает терминал.\n' "$1"
    read -r
    exit "$1"
}
cd "$pilot" || exit 1
printf 'Пилот D1. Четыре сессии, реверсы ±300 об/мин, ожидание метки 250 мс.\n'
printf 'Сверьте кабель D1 с eth0 и готовность механики. Затем пройдёт инвентаризация всех трёх портов.\n'
printf 'В отдельном окне телеметрии будет появляться итоговая метка. Ctrl+C или закрытие окна запрашивает штатный останов.\n\n'
read -r -p 'Введите СТАРТ для запуска оператором или нажмите Enter для выхода: ' ready
if [[ "$ready" != СТАРТ ]]; then exit 130; fi
stamp=$(date +%Y%m%d-%H%M%S)
state=$(mktemp -d)
output="$base/lab_data/nirs-d1-application-pilot-$stamp"
sudo -- "$python" -B -m tools.run_nirs_stand probe 2>&1 | tee "$state/inventory.log"
status=${PIPESTATUS[0]}
if ((status != 0)); then finish "$status"; fi
sudo -- /usr/bin/env "DISPLAY=${DISPLAY:?}" "XAUTHORITY=${XAUTHORITY:-$HOME/.Xauthority}" QT_QPA_PLATFORM=xcb \
    "$python" -u -B -m tools.run_nirs_d1_publications \
    --kit "$kit" --output "$output" --max-close-to-final-ms 300 --allow-motion 2>&1 | tee "$state/pilot.log"
status=${PIPESTATUS[0]}
if [[ -f "$output/integration-verdict.json" ]]; then
    "$python" -B "$kit/nirs-window-link/pilot/verify_integration.py" "$output" > "$state/verification.json"
    verify_status=$?
    if ((verify_status != 0 && status == 0)); then status=$verify_status; fi
fi
if [[ -d "$output" ]]; then
    "$python" -B - "$output" "$state" "$pilot/preflight" "$study/NIRS-D1-application-pilot-$stamp.zip" <<'PY'
from hashlib import sha256
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

data, state, preflight, destination = map(Path, sys.argv[1:])
files = {p.relative_to(data).as_posix():p for p in data.rglob("*") if p.is_file()}
for directory, prefix in ((state, "operator"), (preflight, "preflight")):
    files.update({f"{prefix}/{p.name}":p for p in directory.iterdir() if p.is_file()})
inventory = Path((state / "inventory.log").read_text().splitlines()[-1])
if inventory.is_file():
    files["operator/inventory.json"] = inventory
with TemporaryDirectory(dir=destination.parent) as temp:
    archive = Path(temp)/destination.name
    with ZipFile(archive, "x", ZIP_DEFLATED) as z:
        sums = []
        for name, path in sorted(files.items()):
            contents = path.read_bytes()
            z.writestr(name, contents)
            sums.append(f"{sha256(contents).hexdigest()}  {name}\n")
        z.writestr("SHA256SUMS", "".join(sums))
    with ZipFile(archive) as z:
        if z.testzip() is not None:
            raise RuntimeError("Archive verification failed")
    archive.replace(destination)
print(destination)
PY
    archive_status=$?
    if ((archive_status != 0 && status == 0)); then status=$archive_status; fi
fi
finish "$status"

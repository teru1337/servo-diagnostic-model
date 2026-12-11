#!/bin/bash
cd /home/test/Desktops/Desktop1/servo-combined
sudo /home/test/Desktops/Desktop1/servo-combined/.venv/bin/python -u -m tools.run_nirs_series --resume 2>&1 | tee -a /home/test/Desktops/Desktop1/servo-combined/lab_data/nirs-new-series-2026-11-20/logs/supervisor_combined.log
run_status=${PIPESTATUS[0]}
printf '%s\n' "$run_status" > /home/test/Desktops/Desktop1/servo-combined/lab_data/nirs-new-series-2026-11-20/logs/combined_exit_code.txt
printf '\nCollection finished, code: %s\n' "$run_status"

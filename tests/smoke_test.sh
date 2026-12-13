#!/usr/bin/env bash
set -euo pipefail
python3 -c "import openmv, serial, usb.core, PIL, numpy; print('imports OK:', openmv.__version__)"
openmv --help >/dev/null
mpremote --version
dfu-util --version | head -n 2
python3 scripts/omv_run.py --help >/dev/null
python3 scripts/omv_watch.py --help >/dev/null
bash -n scripts/omv.sh
python3 -m py_compile scripts/omv_run.py scripts/mail_alert.py scripts/omv_watch.py examples/cam_smoke.py watch_alert.py
echo "smoke_test OK"

#!/usr/bin/env bash
set -euo pipefail
python3 -c "import openmv, serial, usb.core, PIL, numpy; print('imports OK:', openmv.__version__)"
openmv --help >/dev/null
mpremote --version
dfu-util --version | head -n 2
python3 scripts/omv_run.py --help >/dev/null
python3 scripts/omv_watch.py --help >/dev/null
python3 scripts/omv_preview.py --help >/dev/null
python3 scripts/omv_flash.py --help >/dev/null
bash -n scripts/omv.sh
python3 -m py_compile scripts/omv_run.py scripts/mail_alert.py scripts/omv_watch.py scripts/omv_preview.py scripts/omv_flash.py examples/cam_smoke.py watch_alert.py test.py tests/test_preview_http.py tests/test_watch_and_run.py
python3 -m unittest discover -s tests -p "test_*.py" -v
echo "smoke_test OK"

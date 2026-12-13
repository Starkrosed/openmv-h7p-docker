FROM python:3.11-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends dfu-util libusb-1.0-0 usbutils curl ca-certificates libsdl2-2.0-0 && rm -rf /var/lib/apt/lists/*
WORKDIR /workspace
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
ENV SDL_VIDEODRIVER=dummy PYTHONUNBUFFERED=1

FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    APMYX_DATA_DIR=/var/lib/apmyx \
    APMYX_MUSIC_DIR=/music

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates qemu-system-x86 procps \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY backend/runtime-requirements.txt ./backend/runtime-requirements.txt

RUN pip install --no-cache-dir \
    -r ./backend/runtime-requirements.txt \
    psutil==7.2.2 \
    truststore==0.10.5 \
    "fastapi>=0.115,<1" \
    "uvicorn>=0.34,<1"

COPY backend ./backend
COPY src ./src
COPY web ./web
COPY scripts/wrappers ./scripts/wrappers
COPY setup-wrapper-lite-qemu.sh ./setup-wrapper-lite-qemu.sh

RUN mkdir -p /var/lib/apmyx /music

EXPOSE 8080

CMD ["python", "-m", "uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "8080"]

FROM python:3.12-slim-trixie

# System deps
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    firefox-esr \
    wget \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Geckodriver
ARG TARGETARCH=amd64
RUN if [ "$TARGETARCH" = "arm64" ]; then \
      GECKO_ARCH="linux-aarch64"; \
    else \
      GECKO_ARCH="linux64"; \
    fi && \
    GECKO_VER=$(curl -sL https://api.github.com/repos/mozilla/geckodriver/releases/latest | grep tag_name | cut -d'"' -f4) && \
    wget -q "https://github.com/mozilla/geckodriver/releases/download/${GECKO_VER}/geckodriver-${GECKO_VER}-${GECKO_ARCH}.tar.gz" -O /tmp/gecko.tar.gz && \
    tar -xzf /tmp/gecko.tar.gz -C /usr/local/bin && \
    rm /tmp/gecko.tar.gz

RUN pip install --no-cache-dir yt-dlp

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
RUN pip install --no-cache-dir python-dotenv nvidia-riva-client

COPY ./src /app/src

RUN mkdir -p /app/output

ENV HEADLESS=true
ENV NO_SANDBOX=1

ENTRYPOINT ["python", "/app/src/download_latest.py"]
CMD ["-c", "/app/config.yml", "--transcribe", "--json"]

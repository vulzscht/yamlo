# yamlo: one image, two commands (`yamlo web`, `yamlo worker`).
# Phase 0 holds only the web side and the worker; beets, ffmpeg, flac and
# the rest come with phase 1.
FROM docker.io/library/python:3.13-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY yamlo ./yamlo
RUN pip install . && rm -rf /src

# any uid works (the deployment sets its own); data in a volume at /data
RUN useradd --system --uid 10001 --home-dir /data --no-create-home yamlo \
    && mkdir /data && chown 10001 /data
USER 10001
WORKDIR /data
ENV YAMLO_DATA_DIR=/data
EXPOSE 8080

ENTRYPOINT ["yamlo"]
CMD ["web"]

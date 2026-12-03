# yamlo: one image, two commands (`yamlo web`, `yamlo worker`).
#
#   docker build --target test .   ruff and the tests, inside the tools they need
#   docker build .                 the runtime image
#
# The audio tools: ffmpeg (decode, the replaygain backend, fixture audio),
# flac (`flac -t`, sample-exact encodes), wavpack (wvunpack for *.iso.wv
# images ffmpeg cannot read), fpcalc (beets' chroma), zbar and tesseract
# (barcodes and catalogue numbers on scans; eng, jpn, rus).
FROM docker.io/library/python:3.13-slim-trixie AS base
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ffmpeg \
      flac \
      libchromaprint-tools \
      tesseract-ocr \
      tesseract-ocr-eng \
      tesseract-ocr-jpn \
      tesseract-ocr-rus \
      wavpack \
      zbar-tools \
 && rm -rf /var/lib/apt/lists/* \
 && ffmpeg -hide_banner -version | head -1 \
 && flac --version \
 && zbarimg --version \
 && tesseract --list-langs
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

FROM base AS test
WORKDIR /src
COPY . .
RUN pip install -e '.[dev]' \
 && ruff check . \
 && ruff format --check . \
 && pytest -q

FROM base
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY yamlo ./yamlo
RUN pip install . && rm -rf /src && beet version
# any uid works (the deployment sets its own); data in a volume at /data
RUN useradd --system --uid 10001 --home-dir /data --no-create-home yamlo \
    && mkdir /data && chown 10001 /data
USER 10001
WORKDIR /data
ENV YAMLO_DATA_DIR=/data HOME=/data
EXPOSE 8080
ENTRYPOINT ["yamlo"]
CMD ["web"]

# The Diary application image. Build context is this repository root:
#   docker build -t anotherme-app-diary .
FROM python:3.12.16-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS build
ENV PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /build
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
COPY sdk /sdk
COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir --require-hashes -r requirements.txt \
    && pip install --no-cache-dir --no-deps /sdk

FROM python:3.12.16-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    ANOTHERME_DATA_DIR=/data
RUN groupadd --system diary \
    && useradd --system --gid diary --create-home diary \
    && mkdir -p /data \
    && chown diary:diary /data
WORKDIR /app
COPY --from=build /opt/venv /opt/venv
COPY diary_app ./diary_app
COPY migrations ./migrations
COPY static ./static
USER diary
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=6 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health/ready', timeout=2).read()"]
CMD ["uvicorn", "diary_app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]

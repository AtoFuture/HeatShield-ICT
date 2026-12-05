# Build ONLY a context produced by scripts/e7_build_release_inputs.py.
FROM python:3.12.10-slim-bookworm@sha256:fd95fa221297a88e1cf49c55ec1828edd7c5a428187e67b5d1805692d11588db
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1 \
    HEATSHIELD_PROFILE=public_baseline_v1 HEATSHIELD_NO_BROWSER=1 \
    HEATSHIELD_HOST=0.0.0.0 HEATSHIELD_PORT=8000 \
    HEATSHIELD_RUNTIME_DATA_DIR=/app/state \
    OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends libexpat1 \
    && rm -rf /var/lib/apt/lists/*
COPY requirements-runtime.txt /tmp/requirements-runtime.txt
RUN pip install --no-cache-dir --index-url https://repo.huaweicloud.com/repository/pypi/simple --timeout 30 --retries 2 -r /tmp/requirements-runtime.txt
COPY heatshield_v1/ /app/heatshield_v1/
COPY app/ /app/app/
COPY runtime_data/ /app/runtime_data/
COPY models/ /app/models/
COPY demo/ /app/demo/
COPY scripts/ /app/scripts/
COPY .codeartsdoer/ /app/.codeartsdoer/
COPY Dockerfile .dockerignore compose.yml codearts-pipeline.yaml requirements-runtime.txt release_manifest.json release_sources.json ATTRIBUTION.txt DATA_SOURCES.md /app/
RUN python -B scripts/e7_release_guard.py --strict-tree \
    && mkdir -p /app/state/cache /app/state/artifacts/v1 /app/state/logs \
    && chown -R 10001:10001 /app
USER 10001:10001
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=5s --start-period=40s --retries=6 \
    CMD ["python", "-c", "import json,os,sys,urllib.request as u;p=os.environ.get('HEATSHIELD_PORT','8000');d=json.load(u.urlopen('http://127.0.0.1:'+p+'/api/health',timeout=4));sys.exit(0 if d.get('status')=='ok' else 1)"]
LABEL org.opencontainers.image.title="HeatShield public baseline v1" \
      com.heatshield.profile="public_baseline_v1"
CMD ["sh", "-c", "python -B scripts/e7_release_guard.py && python -B scripts/preflight_check.py && exec python -B -m uvicorn app.backend.main:app --host \"$HEATSHIELD_HOST\" --port \"$HEATSHIELD_PORT\""]

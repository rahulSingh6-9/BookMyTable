# BookMyTable recommendation / AI service (FastAPI)
# Python matches the project venv (3.13.0) and pyproject requires-python (>=3.11).
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HF_HOME=/cache/huggingface \
    SENTENCE_TRANSFORMERS_HOME=/cache/huggingface/sentence-transformers \
    TOKENIZERS_PARALLELISM=false

WORKDIR /app

# Dependencies come from the existing requirements.txt. CPU-only torch is
# installed first so sentence-transformers does not pull multi-GB CUDA wheels
# into a memory-constrained development machine.
COPY requirements.txt ./
RUN pip install --no-cache-dir torch --index-url https://download.pytorch.org/whl/cpu \
    && pip install --no-cache-dir -r requirements.txt

# Preserve the existing project layout so PROJECT_ROOT / ml BASE_DIR and all
# ML artifact paths (models/, datasets/, outputs/, ml/) resolve unchanged.
COPY app ./app
COPY ai ./ai
COPY vector ./vector
COPY workers ./workers
COPY scripts ./scripts
COPY ml ./ml
COPY models ./models
COPY datasets ./datasets
COPY outputs ./outputs
COPY artifacts ./artifacts
COPY pyproject.toml ./

RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /cache/huggingface \
    && chown -R appuser:appuser /app /cache/huggingface

USER appuser

# Internal-only service: port is exposed on the Compose network, never published
# to the host.
EXPOSE 8000

CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

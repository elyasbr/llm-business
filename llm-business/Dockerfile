ARG PYTHON_IMAGE=ghcr.io/astral-sh/uv:python3.12-bookworm-slim
FROM ${PYTHON_IMAGE}

ARG TORCH_INDEX_URL=https://download-r2.pytorch.org/whl/cpu
ARG TORCH_WHEEL=

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_TIMEOUT=90 \
    PIP_RETRIES=3 \
    HF_HOME=/home/knowledge/.cache/huggingface \
    HF_HUB_DISABLE_TELEMETRY=1 \
    ANONYMIZED_TELEMETRY=False \
    OMP_NUM_THREADS=2 \
    CLINIC_CHROMA_PATH=/data/chroma

WORKDIR /app
COPY requirements-knowledge.txt requirements-ollama.txt ./
RUN --mount=type=bind,source=wheelhouse,target=/wheelhouse \
    if [ -n "$TORCH_WHEEL" ]; then \
        python -m pip install --no-cache-dir --no-deps "/wheelhouse/$TORCH_WHEEL"; \
    else \
        python -m pip install --no-cache-dir --no-deps --index-url "$TORCH_INDEX_URL" 'torch>=2.6,<3'; \
    fi
RUN python -m pip install --no-cache-dir --index-url https://pypi.org/simple -r requirements-knowledge.txt \
    && python -m pip check

RUN useradd --create-home --uid 10001 knowledge \
    && install -d -o knowledge -g knowledge /data/chroma /data/conversations /data/reservation /data/patients "$HF_HOME"
COPY knowledge_server.py knowledge_query.py knowledge_store.py knowledge_text.py knowledge_assets.py reservation_flow.py patient_store.py conversation_store.py ./
COPY dashboard/swagger/ dashboard/swagger/
COPY examples/ examples/

USER knowledge
EXPOSE 8080
CMD ["python", "knowledge_server.py", "--host", "0.0.0.0", "--port", "8080"]

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DASHBOARD_HOST=0.0.0.0 \
    DASHBOARD_PORT=8080 \
    CLINIC_DB_PATH=/app/data/clinic.db

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

COPY clinic_i18n.py clinic_db.py clinic_ai.py knowledge_store.py knowledge_query.py web_dashboard.py gemini_speech.py deepfa_live.py voice_talk.py README_FA.md .env.example requirements-knowledge.txt ./
COPY dashboard/ ./dashboard/

RUN mkdir -p /app/data

EXPOSE 8080

CMD ["python", "web_dashboard.py", "--host", "0.0.0.0", "--port", "8080"]

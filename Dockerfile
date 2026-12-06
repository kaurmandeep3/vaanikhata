FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1
COPY requirements.txt .
RUN pip install --no-cache-dir fastapi "uvicorn[standard]" google-genai pydantic
COPY app ./app
COPY static ./static
# Cloud Run sets $PORT. One worker only: state (sessions, lockout) lives in memory and the demo DB is a local file.
CMD exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8080} --workers 1

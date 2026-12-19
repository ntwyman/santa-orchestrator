FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements-temporal.txt .
RUN pip install --no-cache-dir -r requirements-temporal.txt \
    && groupadd -g 10001 worker && useradd -u 10001 -g worker worker \
    && install -d -m 0700 -o worker -g worker /state
COPY temporal_spike temporal_spike
COPY worker_adapter worker_adapter
COPY deployment deployment
USER 10001:10001
CMD ["python", "-m", "deployment.pilot", "serve"]

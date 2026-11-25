FROM python:3.12-slim

WORKDIR /app

COPY services/sync/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY services/sync/pure_client.py services/sync/sync.py ./

# Single run by default (Kubernetes CronJob). For a self-scheduling container:
#   command: ["python", "sync.py", "--schedule", "0 3 * * *", "--run-now"]
CMD ["python", "sync.py"]

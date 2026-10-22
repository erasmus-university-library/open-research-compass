FROM python:3.10-slim

WORKDIR /app

COPY services/mcp-postgres/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY services/mcp-postgres/mcp_server.py .

EXPOSE 9000

CMD ["python", "mcp_server.py"]

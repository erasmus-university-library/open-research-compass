FROM python:3.10-slim

WORKDIR /app

COPY services/mcp/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY services/mcp/mcp_server.py .

EXPOSE 9000

CMD ["python", "mcp_server.py"]

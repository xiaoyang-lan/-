FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    GOVERNANCE_DATA_DIR=/var/data

WORKDIR /app
COPY . /app
RUN mkdir -p /var/data && chmod 700 /var/data

EXPOSE 10000
CMD ["sh", "-c", "python server.py --cloud --host 0.0.0.0 --port ${PORT:-10000}"]

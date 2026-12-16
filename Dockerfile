FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

ENV PORT=8780 \
    FREIGHT_DATA_DIR=/data \
    PYTHONUNBUFFERED=1

EXPOSE 8780

CMD ["sh", "-c", "python -m freightmvp app --host 0.0.0.0 --port ${PORT:-8780} --no-review --allow-host '*'" ]

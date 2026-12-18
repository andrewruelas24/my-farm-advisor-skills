FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_PIPELINE_DATA_ROOT=/runtime \
    GROWER=assignment-iowa-grower \
    FARM=iowa-demo-farm \
    PORT=8050

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY scripts/ /app/scripts/
WORKDIR /app/scripts

EXPOSE 8050
CMD ["sh", "-c", "gunicorn --bind 0.0.0.0:${PORT} --workers 1 --threads 4 --timeout 180 --access-logfile - wsgi:server"]

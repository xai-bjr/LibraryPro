FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    LIBRARYPRO_ENV=production \
    LIBRARYPRO_COOKIE_SECURE=1 \
    LIBRARYPRO_DATABASE=/data/librarypro.sqlite3 \
    LIBRARYPRO_BACKUP_DIR=/data/backups

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && addgroup --system librarypro \
    && adduser --system --ingroup librarypro librarypro \
    && mkdir -p /data/backups /app/instance \
    && chown -R librarypro:librarypro /data /app

COPY --chown=librarypro:librarypro . .
USER librarypro

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "from urllib.request import urlopen; urlopen('http://127.0.0.1:8000/health', timeout=3).read()"

CMD ["gunicorn", "--workers", "2", "--threads", "4", "--timeout", "60", "--bind", "0.0.0.0:8000", "--access-logfile", "-", "--error-logfile", "-", "wsgi:app"]

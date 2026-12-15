FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TZ=Europe/Amsterdam
WORKDIR /srv

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
# bestanden op de NAS zijn soms 700; de app draait als uid 1000 en moet ze kunnen lezen
RUN chmod -R a+rX /srv/app

RUN useradd -r -u 1000 huizen && mkdir -p /data && chown huizen /data
USER huizen

EXPOSE 8000
HEALTHCHECK --interval=5m --timeout=10s --start-period=2m \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=5).status==200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]

FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends libpq5 libreoffice-writer fonts-liberation && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
ENV DATA_DIR=/data PRODUCTION=1
RUN useradd -m app && mkdir /data && chown app /data
USER app
EXPOSE 8000
CMD ["gunicorn", "-w", "2", "--threads", "4", "--timeout", "120", "-b", "0.0.0.0:8000", "run:app"]

FROM python:3.11-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends smartmontools \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY *.py config.json ./
COPY static/index.html ./static/index.html
RUN mkdir -p /app/data

ENV PYTHONUNBUFFERED=1 \
    WEB_HOST=0.0.0.0 \
    WEB_PORT=8788

EXPOSE 8788
CMD ["python3", "app.py"]

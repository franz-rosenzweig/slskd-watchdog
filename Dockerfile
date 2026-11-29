FROM python:3.13-alpine
RUN apk add --no-cache docker-cli
COPY slskd-watchdog.py /app/slskd-watchdog.py
ENTRYPOINT ["python3", "/app/slskd-watchdog.py"]

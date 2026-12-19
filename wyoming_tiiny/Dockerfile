# Wyoming Tiiny: one image for the Home Assistant app and for plain Docker.
# Home Assistant passes its settings in /data/options.json; Docker users set environment variables (see README).
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

WORKDIR /app
COPY app/requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY app/wyoming_tiiny/ ./wyoming_tiiny/
RUN python -m compileall -q wyoming_tiiny

EXPOSE 10300
CMD ["python", "-m", "wyoming_tiiny"]

LABEL io.hass.type="addon" \
      org.opencontainers.image.title="Wyoming Tiiny" \
      org.opencontainers.image.source="https://github.com/TheS1ngularity/wyoming-tiiny" \
      org.opencontainers.image.licenses="MIT"

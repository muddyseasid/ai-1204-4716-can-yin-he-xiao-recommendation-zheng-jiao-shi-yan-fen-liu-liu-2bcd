FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    COUPON_AB_DB_PATH=/app/data/coupon_ab_breaker.sqlite3 \
    COUPON_AB_POLICY_PATH=/app/configs/ab_policy.json

WORKDIR /app

COPY configs ./configs
COPY sample_data ./sample_data
COPY src ./src
COPY tests ./tests
COPY docs ./docs
COPY README.md pyproject.toml requirements.txt ./

RUN mkdir -p /app/data

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=3s --start-period=5s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)"

CMD ["python3", "-m", "coupon_ab_breaker.server", "--host", "0.0.0.0", "--port", "8000"]

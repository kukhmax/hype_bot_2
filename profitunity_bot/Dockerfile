ARG PY=3.12
FROM python:${PY}-slim
ENV PYTHONUNBUFFERED=1 TZ=UTC
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY profitunity ./profitunity
COPY bot.py backtest.py optimize.py config.toml ./
VOLUME /app/data
CMD ["python", "bot.py", "--config", "config.toml"]

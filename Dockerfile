FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY temperature_collector.py schema.sql ./
USER 10001:10001
ENTRYPOINT ["python", "temperature_collector.py"]
CMD ["run"]

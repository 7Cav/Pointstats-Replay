FROM python:3.12-slim
WORKDIR /app
COPY recorder/ /app/recorder/
COPY web/ /app/web/
COPY maps/ /app/maps/
ENV PYTHONUNBUFFERED=1 DATA_DIR=/app/data/matches
CMD ["python", "recorder/record.py"]

FROM python:3.12-slim
WORKDIR /app
COPY recorder/ /app/recorder/
ENV PYTHONUNBUFFERED=1 DATA_DIR=/app/data/matches
CMD ["python", "recorder/record.py"]

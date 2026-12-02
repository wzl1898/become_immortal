FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
    && groupadd --system story \
    && useradd --system --gid story story \
    && install -d -o story -g story /var/cache/story
COPY alembic.ini ./
COPY backend ./backend
COPY frontend ./frontend
USER story

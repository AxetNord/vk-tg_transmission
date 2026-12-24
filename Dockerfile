FROM python:3.12-slim

# Установка системных зависимостей
RUN apt-get update && apt-get upgrade -y && apt-get install -y --no-install-recommends \
    gcc \
    && rm -rf /var/lib/apt/lists/*

# Создание рабочей директории
WORKDIR /app

# Копирование зависимостей и установка
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Копирование исходного кода
COPY bot.py config.py storage.py warhammer.py ./
COPY data/ ./data/

# Создание директории для данных
RUN mkdir -p /app/data

# Переменные окружения по умолчанию
ENV PYTHONUNBUFFERED=1
ENV DATA_DIR=/app/data
ENV CHAT_MAPPINGS_FILE=/app/data/chat_mappings.json
ENV QUEUE_DIR=/app/data/queue

# Запуск бота
CMD ["python", "bot.py"]

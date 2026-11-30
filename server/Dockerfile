# Сервер SFERA: распознавание речи (faster-whisper), разбор фраз, синтез ответов (Silero)
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    SFERA_MODELS_DIR=/models \
    HF_HOME=/models/hf \
    HF_HUB_DISABLE_XET=1
# HF_HUB_DISABLE_XET: обычная загрузка моделей с Hugging Face — новая (Xet)
# на проверке обрывалась с ошибкой CAS Client Error

# torch только для Silero, CPU-сборка: без CUDA образ меньше на несколько гигабайт
RUN pip install torch==2.5.1 --index-url https://download.pytorch.org/whl/cpu

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt tzdata

COPY sfera_server ./sfera_server
COPY tools ./tools

EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s --start-period=600s \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8765/v1/health', timeout=4)"
CMD ["uvicorn", "sfera_server.app:app", "--host", "0.0.0.0", "--port", "8765"]

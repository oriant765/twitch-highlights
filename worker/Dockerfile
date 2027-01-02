FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HF_XET_RECONSTRUCTION_DOWNLOAD_BUFFER_LIMIT=134217728
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates curl nfs-common \
    && curl -fsSL https://github.com/huggingface/hf-mount/releases/download/v0.15.0/hf-mount-x86_64-linux -o /usr/local/bin/hf-mount \
    && curl -fsSL https://github.com/huggingface/hf-mount/releases/download/v0.15.0/hf-mount-nfs-x86_64-linux -o /usr/local/bin/hf-mount-nfs \
    && chmod +x /usr/local/bin/hf-mount /usr/local/bin/hf-mount-nfs \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY main.py groq_pipeline.py vision_pipeline.py gemini_video_pipeline.py segment_pipeline.py scheduler.py ./
EXPOSE 8080
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080", "--timeout-keep-alive", "120"]

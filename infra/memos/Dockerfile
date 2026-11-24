FROM python:3.11-slim

RUN apt-get update && apt-get install -y \
    gcc \
    g++ \
    build-essential \
    libffi-dev \
    python3-dev \
    curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
ENV HF_ENDPOINT=https://hf-mirror.com

COPY docker/requirements.txt /app/docker/requirements.txt
RUN pip install --upgrade pip \
    && pip install --no-cache-dir -r /app/docker/requirements.txt

COPY docker/ /app/docker/
COPY src/ /app/src/
COPY patches/force_glm52_no_thinking.py /tmp/force_glm52_no_thinking.py
COPY patches/disable_bge_m3_dimensions.py /tmp/disable_bge_m3_dimensions.py
COPY patches/preserve_retrieval_scores.py /tmp/preserve_retrieval_scores.py

# Fail the image build if the fixed source no longer has the expected shape or
# if a synthesized OpenAI-compatible request does not carry every no-thinking
# control used by the shared LiteLLM route.
# Also fail if disabling reranking drops the underlying recall scores.
RUN python /tmp/force_glm52_no_thinking.py /app/src --verify \
    && python /tmp/disable_bge_m3_dimensions.py /app/src --verify \
    && python /tmp/preserve_retrieval_scores.py /app/src --verify \
    && rm /tmp/force_glm52_no_thinking.py /tmp/disable_bge_m3_dimensions.py \
       /tmp/preserve_retrieval_scores.py

ENV PYTHONPATH=/app/src
EXPOSE 8000
CMD ["uvicorn", "memos.api.server_api:app", "--host", "0.0.0.0", "--port", "8000"]

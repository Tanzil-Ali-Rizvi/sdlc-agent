# The production image (Hugging Face Spaces: Docker SDK, port 7860, non-root uid 1000).
FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*
RUN useradd -m -u 1000 agent
WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir .

USER agent
ENV AGENT_DATA_DIR=/tmp/sdlc-agent \
    PYTHONUNBUFFERED=1 \
    GIT_TERMINAL_PROMPT=0
EXPOSE 7860
HEALTHCHECK --interval=30s --timeout=5s CMD curl -fs localhost:7860/health || exit 1
CMD ["uvicorn", "sdlc_agent.service:app", "--host", "0.0.0.0", "--port", "7860", "--no-access-log"]

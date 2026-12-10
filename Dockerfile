FROM python:3.15-slim
# Static ffmpeg 9: Debian's 7.1 can't read animated webp.
COPY --from=mwader/static-ffmpeg:9.1 /ffmpeg /ffprobe /usr/local/bin/
COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev
RUN useradd --uid 1000 --create-home simug && mkdir -p /workspace/simug/data /workspace/simug/app && chown simug /workspace/simug/data /workspace/simug/app
ENV PATH=/app/.venv/bin:$PATH
USER simug
CMD ["python", "-m", "simug"]

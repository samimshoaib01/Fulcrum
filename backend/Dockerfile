FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY pyproject.toml ./
COPY fulcrum ./fulcrum
RUN python -m pip install --no-cache-dir --upgrade 'pip>=26.2,<27' \
    && python -m pip install --no-cache-dir '.[postgres]'

USER 10001:10001
EXPOSE 8000
CMD ["uvicorn", "fulcrum.main:app", "--host", "0.0.0.0", "--port", "8000"]

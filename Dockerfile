# The website and the import service. docker-compose.yml starts one container of each.
FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir ".[site]" && rm -rf build src

ENV PYTHONUNBUFFERED=1
CMD ["adcom-analytics", "serve", "--host", "0.0.0.0"]

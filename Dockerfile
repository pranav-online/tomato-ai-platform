FROM node:22-slim AS web
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
RUN npm run build

FROM python:3.13-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# Baked in, so a restart never depends on the model host being up.
COPY scripts/fetch_model.py scripts/
RUN python scripts/fetch_model.py
COPY config/ config/
COPY db/ db/
COPY tomato/ tomato/
COPY --from=web /web/out web/out
RUN useradd --no-create-home app
USER app
EXPOSE 8000
# Everything in one container. docker-compose.yml overrides this with one service per container.
CMD ["python", "-m", "tomato.allinone"]

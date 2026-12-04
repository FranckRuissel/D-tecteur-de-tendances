FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Compte sans privilege : l'API et le worker ne tournent jamais en root
RUN useradd --create-home --uid 1000 app
COPY --chown=app:app . .
# Dossiers ecrits par l'application. Un volume nomme neuf reprend ce proprietaire.
# Un volume deja cree en root se corrige une fois : make droits-volumes
RUN mkdir -p data/cache data/outbox data/suivi data/import && chown -R app:app data
USER app

EXPOSE 8000
CMD ["uvicorn", "api:app", "--host", "0.0.0.0", "--port", "8000"]

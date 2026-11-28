FROM python:3.12-slim AS base

WORKDIR /srv
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/srv

# Dependencies come from pyproject.toml, the single source of truth.
COPY pyproject.toml ./
RUN python -c "import tomllib; p = tomllib.load(open('pyproject.toml', 'rb'))['project']; open('/tmp/req.txt', 'w').write('\n'.join(p['dependencies'])); open('/tmp/req-dev.txt', 'w').write('\n'.join(p['optional-dependencies']['dev']))"


# The dev stage comes before runtime on purpose: the classic builder
# (no buildx) builds every stage up to the target, in file order.
FROM base AS dev
RUN pip install --no-cache-dir -r /tmp/req.txt -r /tmp/req-dev.txt
COPY . .
CMD ["pytest", "--cov", "--cov-report=term-missing"]


FROM base AS runtime
RUN pip install --no-cache-dir -r /tmp/req.txt
COPY app ./app
COPY services ./services
CMD ["uvicorn", "app.api.main:app", "--host", "0.0.0.0", "--port", "8000"]

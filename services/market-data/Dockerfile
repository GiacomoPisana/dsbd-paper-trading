# syntax=docker/dockerfile:1
# Built from the root of the repository: docker build -f services/market-data/Dockerfile .
ARG PYTHON_IMAGE=python:3.12-slim

# --- build: the dependencies, in a virtual environment ------------------------------------------
FROM ${PYTHON_IMAGE} AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
COPY services/market-data/requirements.txt /tmp/requirements.txt
# Exactly the locked versions, checked against their hashes, and only prebuilt wheels.
RUN pip install --require-hashes --only-binary=:all: -r /tmp/requirements.txt
COPY libs/chassis /tmp/chassis
RUN pip install --no-deps /tmp/chassis

# --- runtime: the environment and the code, run by an unprivileged user -------------------------
FROM ${PYTHON_IMAGE} AS runtime
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH=/opt/venv/bin:$PATH
RUN groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --no-create-home --shell /usr/sbin/nologin app
COPY --from=build /opt/venv /opt/venv
WORKDIR /srv
# Owned by root and only readable by the service: the process cannot change its own code.
COPY services/market-data/alembic.ini ./
COPY services/market-data/migrations ./migrations
COPY services/market-data/app ./app
USER app
EXPOSE 8000
CMD ["uvicorn", "--factory", "app.main:create_app", \
     "--host", "0.0.0.0", "--port", "8000", \
     "--no-server-header", "--timeout-graceful-shutdown", "10"]

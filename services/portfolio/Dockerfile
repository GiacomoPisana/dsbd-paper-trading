# syntax=docker/dockerfile:1
# Built from the root of the repository: docker build -f services/portfolio/Dockerfile .
ARG PYTHON_IMAGE=python:3.12-slim

# --- proto: the gRPC code, generated from proto/ (grpcio-tools stays in this stage) -------------
FROM ${PYTHON_IMAGE} AS proto
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
COPY services/portfolio/requirements.txt services/portfolio/requirements-build.txt /tmp/
RUN pip install --require-hashes --only-binary=:all: -r /tmp/requirements-build.txt
COPY proto /src/proto
COPY scripts/gen-proto.sh /src/scripts/gen-proto.sh
RUN PYTHON=python bash /src/scripts/gen-proto.sh /opt/gen

# --- build: the dependencies, in a virtual environment ------------------------------------------
FROM ${PYTHON_IMAGE} AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
COPY services/portfolio/requirements.txt /tmp/requirements.txt
# Exactly the locked versions, checked against their hashes, and only prebuilt wheels.
RUN pip install --require-hashes --only-binary=:all: -r /tmp/requirements.txt
COPY libs/chassis /tmp/chassis
RUN pip install --no-deps /tmp/chassis

# --- runtime: the environment and the code, run by an unprivileged user -------------------------
FROM ${PYTHON_IMAGE} AS runtime
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH=/opt/venv/bin:$PATH \
    PYTHONPATH=/srv/gen
RUN groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --no-create-home --shell /usr/sbin/nologin app
COPY --from=build /opt/venv /opt/venv
WORKDIR /srv
# Owned by root and only readable by the service: the process cannot change its own code.
COPY --from=proto /opt/gen ./gen
COPY services/portfolio/alembic.ini ./
COPY services/portfolio/migrations ./migrations
COPY services/portfolio/app ./app
USER app
# 8000: REST for users; 50051: gRPC for orders
EXPOSE 8000 50051
CMD ["uvicorn", "--factory", "app.main:create_app", \
     "--host", "0.0.0.0", "--port", "8000", \
     "--no-server-header", "--timeout-graceful-shutdown", "10"]

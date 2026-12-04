# Production image for running ps-discovery as a Kubernetes job against a
# PostgreSQL database. It installs the PostgreSQL engine and workload capture
# packages only, with the hashes from requirements/setup-lock.txt, the same way
# setup.sh does.
FROM pscale.dev/wolfi-prod/python:3.13-dev AS builder

USER root
WORKDIR /src

COPY requirements/setup-pip.txt requirements/setup-lock.txt requirements/
RUN python -m venv /venv && \
    /venv/bin/pip install --no-cache-dir --require-hashes --only-binary :all: \
        -r requirements/setup-pip.txt && \
    /venv/bin/pip install --no-cache-dir --require-hashes --only-binary :all: \
        -c requirements/setup-lock.txt \
        pyyaml sqlparse psycopg2-binary pglast

COPY . .
RUN /venv/bin/pip install --no-cache-dir --no-deps .

FROM pscale.dev/wolfi-prod/python:3.13

COPY --from=builder /venv /venv

ENV PATH=/venv/bin:$PATH
USER 65532:65532
WORKDIR /work
ENTRYPOINT ["ps-discovery"]

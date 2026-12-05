# Tagged by a hash of this file and the requirements files.
FROM docker.io/1password/op:2.43.0@sha256:8e751969bdf5aa4e809486b1c49f5aff7ef342e0e4eabe7abbfc233c22543524 AS op

# Debian (glibc): the runner injects its node binary to run actions/checkout.
FROM docker.io/library/python:3.14-slim-trixie@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604

RUN apt-get update \
    && apt-get install -y --no-install-recommends git openssh-client \
    && rm -rf /var/lib/apt/lists/*

COPY --from=op /usr/local/bin/op /usr/local/bin/op

COPY requirements.txt requirements.yaml /tmp/ansible/
RUN pip install --no-cache-dir --require-hashes -r /tmp/ansible/requirements.txt \
    && ansible-galaxy collection install -r /tmp/ansible/requirements.yaml -p /usr/share/ansible/collections \
    && rm -rf /tmp/ansible /root/.ansible

LABEL org.opencontainers.image.source="https://github.com/materia-ops/home-ops"

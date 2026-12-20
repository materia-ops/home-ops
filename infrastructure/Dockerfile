# Tagged by a hash of this file and the requirements files.
FROM docker.io/1password/op:2.44.0@sha256:c10e5bcacebcfe076103a1346db6844b40951ddefb6c9c74b0f54ef7c0892a53 AS op

# Debian (glibc): the runner injects its node binary to run actions/checkout.
FROM docker.io/library/python:3.14-slim-trixie@sha256:f184ac0582d6fbb935f7398493e0e2dc0a378afb0ee0ce9fe9cf42529e419f76

RUN apt-get update \
    && apt-get install -y --no-install-recommends git openssh-client \
    && rm -rf /var/lib/apt/lists/*

COPY --from=op /usr/local/bin/op /usr/local/bin/op

COPY requirements.txt requirements.yaml /tmp/ansible/
RUN pip install --no-cache-dir --require-hashes -r /tmp/ansible/requirements.txt \
    && ansible-galaxy collection install -r /tmp/ansible/requirements.yaml -p /usr/share/ansible/collections \
    && rm -rf /tmp/ansible /root/.ansible

LABEL org.opencontainers.image.source="https://github.com/materia-ops/home-ops"

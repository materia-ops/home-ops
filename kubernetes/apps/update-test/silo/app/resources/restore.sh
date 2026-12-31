#!/usr/bin/env bash
# Downloads the newest base backup of Silo's database into /data/pgdata and
# leaves it ready to replay the archive up to its end. Only reads the bucket.
set -euo pipefail

barman-cloud-restore --endpoint-url "${ENDPOINT_URL}" "${BUCKET}" "${SERVER}" latest /data/pgdata
: >/data/pgdata/postgresql.auto.conf
touch /data/pgdata/recovery.signal
chmod 0700 /data/pgdata
echo "[update-test] base backup restored, $(du -sh /data/pgdata | cut -f1)"

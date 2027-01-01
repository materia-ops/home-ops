#!/bin/sh
# Fetches the newest site into /site/current every five minutes. A failed try keeps the site that is there.
trap 'kill "$pid" 2>/dev/null; exit 0' TERM
image=ghcr.io/materia-ops/materia-docs

fetch() {
  digest=$(oras resolve "$image:latest") || return 1
  new=$(echo "$digest" | cut -d: -f2)
  [ "$(readlink /site/current)" = "$new" ] && return 0
  rm -rf "/site/$new" /tmp/pull
  mkdir "/site/$new" || return 1
  oras pull --no-tty "$image@$digest" -o /tmp/pull >/dev/null || return 1
  tar -xzf /tmp/pull/site.tar.gz -C "/site/$new" || return 1
  [ -f "/site/$new/front/index.html" ] && [ -f "/site/$new/full/me/index.html" ] || return 1
  old=$(readlink /site/current)
  ln -s "$new" /site/next && mv -fT /site/next /site/current || return 1
  for dir in /site/*/; do
    name=$(basename "$dir")
    case "$name" in "$new" | "$old" | current | lost+found) ;; *) rm -rf "$dir" ;; esac
  done
  rm -rf /tmp/pull
  echo "now serving $digest"
}

while true; do
  rm -f /site/next
  fetch || echo "could not fetch the site, trying again in five minutes"
  sleep 300 & pid=$!
  wait "$pid"
done

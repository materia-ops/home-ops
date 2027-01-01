#!/bin/sh
# Fetches the newest site into /site/current every five minutes. A failed try keeps the site that is there.
# /site/state says "stale" once the site is two days old: a new one is built every day.
trap 'kill "$pid" 2>/dev/null; exit 0' TERM
image=ghcr.io/materia-ops/materia-docs

fetch() {
  digest=$(timeout 60 oras resolve "$image:latest") || return 1
  new=$(echo "$digest" | cut -d: -f2)
  [ "$(readlink /site/current)" = "$new" ] && return 0
  rm -rf "/site/$new" /tmp/pull
  mkdir "/site/$new" || return 1
  timeout 240 oras pull --no-tty "$image@$digest" -o /tmp/pull >/dev/null || return 1
  tar -xzf /tmp/pull/site.tar.gz -C "/site/$new" || return 1
  [ -f "/site/$new/front/index.html" ] && [ -f "/site/$new/full/me/index.html" ] || return 1
  old=$(readlink /site/current)
  ln -s "$new" /site/next && mv -fT /site/next /site/current || return 1
  for dir in /site/*/; do
    name=$(basename "$dir")
    case "$name" in "$new" | "$old" | current | lost+found | pulls) ;; *) rm -rf "$dir" ;; esac
  done
  rm -rf /tmp/pull
  echo "now serving $digest"
}

while true; do
  rm -f /site/next
  fetch || echo "could not fetch the site, trying again soon"
  pause=300 state=stale
  [ -e /site/current ] || pause=60
  [ -z "$(find -L /site/current -maxdepth 0 -mmin -2880 2>/dev/null)" ] || state=fresh
  printf %s "$state" >/site/state
  sleep "$pause" & pid=$!
  wait "$pid"
done

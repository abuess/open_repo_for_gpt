#!/bin/sh
# Ежедневный дамп базы тренера: /opt/telegram-coach/backups, хранится 14 последних.
# Каталог secrets (токены) в дамп не входит: он не в базе.
set -eu
DIR="$(cd "$(dirname "$0")/.." && pwd)/backups"
KEEP=14
mkdir -p "$DIR"
chmod 700 "$DIR"
STAMP="$(date +%Y%m%d-%H%M)"
OUT="$DIR/coach-$STAMP.sql.gz"
docker exec telegram-coach-db pg_dump -U coach -d coach --no-owner | gzip -9 > "$OUT.tmp"
mv "$OUT.tmp" "$OUT"
chmod 600 "$OUT"
ls -1t "$DIR"/coach-*.sql.gz | tail -n +$((KEEP + 1)) | xargs -r rm -f
echo "$(date -Iseconds) ok $(du -h "$OUT" | cut -f1) $OUT"

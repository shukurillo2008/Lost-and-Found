#!/bin/sh
# Daily backup of the Lost & Found SQLite database and uploaded media.
#
# Install on the server (runs at 03:30 every night, keeps 14 days):
#   install -m 755 deploy/backup.sh /usr/local/bin/lnf-backup.sh
#   echo "30 3 * * * root /usr/local/bin/lnf-backup.sh" > /etc/cron.d/lnf-backup
#
# Restore: stop the stack, copy db-*.sqlite3 back to /app/data/db.sqlite3 in
# the sqlite_data volume (and untar media-*.tar.gz into the media volume),
# then start the stack again.
set -eu

DEST=${LNF_BACKUP_DIR:-/var/backups/lnf}
KEEP_DAYS=${LNF_BACKUP_KEEP_DAYS:-14}
STAMP=$(date +%F-%H%M)
LOG=/var/log/lnf-backup.log

mkdir -p "$DEST"
chmod 700 "$DEST"

# Online, consistent copy through SQLite's backup API (safe while the web,
# bot and worker keep writing).
docker exec lnf_web python -c "
import sqlite3
src = sqlite3.connect('/app/data/db.sqlite3')
dst = sqlite3.connect('/app/data/backup-tmp.sqlite3')
src.backup(dst)
dst.close()
ok = sqlite3.connect('/app/data/backup-tmp.sqlite3').execute('PRAGMA integrity_check').fetchone()[0]
raise SystemExit(0 if ok == 'ok' else 'integrity_check failed: ' + ok)
"
docker cp lnf_web:/app/data/backup-tmp.sqlite3 "$DEST/db-$STAMP.sqlite3"
docker exec lnf_web rm -f /app/data/backup-tmp.sqlite3
gzip -f "$DEST/db-$STAMP.sqlite3"

docker exec lnf_web tar -C /app -czf - media > "$DEST/media-$STAMP.tar.gz"

find "$DEST" -name 'db-*.sqlite3.gz' -mtime +"$KEEP_DAYS" -delete
find "$DEST" -name 'media-*.tar.gz' -mtime +"$KEEP_DAYS" -delete

echo "$(date '+%F %T') backup ok: db-$STAMP.sqlite3.gz media-$STAMP.tar.gz" >> "$LOG"

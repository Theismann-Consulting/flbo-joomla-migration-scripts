#!/usr/bin/env bash
# Simulate the manual admin clicks jmig waits for (test rig only).
#   simulate.sh upgrade 4.4.14   → pretend Joomla Update ran (rewrites version files)
#   simulate.sh dbfix            → pretend System → Database → Fix ran (records schema version)
set -euo pipefail
cd "$(dirname "$0")"
SITE=.data/site
case "$1" in
  upgrade)
    IFS=. read -r MA MI PA <<<"$2"
    sed -i.bak -E "s/(const MAJOR_VERSION = )[0-9]+/\1$MA/; s/(const MINOR_VERSION = )[0-9]+/\1$MI/; s/(const PATCH_VERSION = )[0-9]+/\1$PA/" "$SITE/libraries/src/Version.php"
    rm -f "$SITE/libraries/src/Version.php.bak"
    touch "$SITE/administrator/components/com_admin/sql/updates/mysql/$2-2026-01-01.sql" ;;
  dbfix)
    LATEST=$(ls "$SITE/administrator/components/com_admin/sql/updates/mysql" | sed 's/\.sql$//' | sort -V | tail -1)
    docker compose exec -T db mariadb -uj3user -pj3pass j3test -e \
      "DELETE FROM j3t_schemas WHERE extension_id=700; INSERT INTO j3t_schemas VALUES (700,'$LATEST');" ;;
esac
echo "simulated $1"

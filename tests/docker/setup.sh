#!/usr/bin/env bash
# Build the J3 test rig: download Joomla 3.10.12, import its schema, seed known problems.
set -euo pipefail
cd "$(dirname "$0")"
COMPOSE=(docker compose -f docker-compose.yml)
[ "${1:-}" = "--forwarding" ] && COMPOSE+=(-f forwarding.override.yml)
VER=3.10.12
mkdir -p .data
if [ ! -f .data/joomla.zip ]; then
  curl -fsSL -o .data/joomla.zip "https://github.com/joomla/joomla-cms/releases/download/${VER}/Joomla_${VER}-Stable-Full_Package.zip"
fi
rm -rf .data/site && mkdir -p .data/site && unzip -q .data/joomla.zip -d .data/site
"${COMPOSE[@]}" up -d --build
# The SFTP container gets a fresh host key on every rebuild: forget the rig's old one
[ -f ../../.jmig_known_hosts ] && sed -i.bak '/^\[127\.0\.0\.1\]:2222 /d' ../../.jmig_known_hosts && rm -f ../../.jmig_known_hosts.bak
echo "waiting for MariaDB…"
until "${COMPOSE[@]}" exec -T db mariadb -uj3user -pj3pass -e 'select 1' j3test >/dev/null 2>&1; do sleep 2; done

sed 's/#__/j3t_/g' .data/site/installation/sql/mysql/joomla.sql | "${COMPOSE[@]}" exec -T db mariadb -uj3user -pj3pass j3test
# configuration.php from Joomla's own template, with the rig's values. The tmp/log paths
# are deliberately wrong so jmig's auto-heal has something to fix.
python3 - <<'PY'
import re, pathlib
src = pathlib.Path(".data/site/installation/configuration.php-dist").read_text()
vals = {"dbtype": "mysqli", "host": "db", "user": "j3user", "password": "j3pass", "db": "j3test",
        "dbprefix": "j3t_", "secret": "rigsecret0123456", "sitename": "J3 Test",
        "tmp_path": "/old/server/path/tmp", "log_path": "/old/server/path/administrator/logs",
        "error_reporting": "none"}
for k, v in vals.items():
    src = re.sub(rf"(public \${k}\s*=\s*)[^;]*;", lambda m: f"{m.group(1)}'{v}';", src)
pathlib.Path(".data/site/configuration.php").write_text(src)
PY
rm -rf .data/site/installation

# Seed problems the audit should find
"${COMPOSE[@]}" exec -T db mariadb -uj3user -pj3pass j3test <<'SQL'
INSERT INTO j3t_users (id,name,username,email,password,block,sendEmail,registerDate,lastvisitDate,params)
  VALUES (42,'Admin','admin','admin@example.invalid','$2y$10$abcdefghijklmnopqrstuv',0,1,NOW(),NOW(),'{}'),
         (43,'Old','old','old@example.invalid','5f4dcc3b5aa765d61d8327deb882cf99:salt',0,0,NOW(),NOW(),'{}');
INSERT INTO j3t_user_usergroup_map VALUES (42,8),(43,2);
INSERT INTO j3t_extensions (extension_id,package_id,name,type,element,folder,client_id,enabled,access,protected,manifest_cache,params,custom_data,system_data,checked_out,checked_out_time,ordering,state)
  VALUES (10000,0,'Simple Image Gallery','plugin','jw_sig','content',0,1,1,0,'{"version":"3.6.0","author":"JoomlaWorks"}','{}','','',0,'0000-00-00 00:00:00',0,0),
         (10001,0,'com_k2','component','com_k2','',1,1,1,0,'{"version":"2.10.3","author":"JoomlaWorks"}','{}','','',0,'0000-00-00 00:00:00',0,0);
INSERT INTO j3t_update_sites (update_site_id,name,type,location,enabled) VALUES (100,'Dead updates','extension','https://updates.example.invalid/list.xml',1);
INSERT INTO j3t_content (id,asset_id,title,alias,introtext,`fulltext`,state,catid,created,created_by,modified,publish_up,publish_down,images,urls,attribs,metakey,metadesc,metadata,language,access)
  VALUES (1,0,'Gallery','gallery','<p>{gallery}photos/2024{/gallery} {loadposition x}</p><img src="http://dev.example.org/images/a.jpg">','',1,2,NOW(),42,NOW(),NOW(),'0000-00-00 00:00:00','','','{}','','','{}','*',1);
SQL
mkdir -p .data/site/plugins/content/jw_sig .data/site/templates/protostar/html/com_content/article
echo '<?php // override' > .data/site/templates/protostar/html/com_content/article/default.php
mkdir -p .data/site/tmp .data/site/administrator/logs

chmod -R a+rwX .data/site

# Site file for the rig (dummy credentials, git-ignored like every sites/*.env)
SITE_ENV=../../sites/local-j3test.env
cat > "$SITE_ENV" <<'ENV'
# Local Docker test rig (tests/docker/setup.sh). Not a real site.
JMIG_SITE_URL=http://localhost:8088
JMIG_SFTP_HOST=127.0.0.1
JMIG_SFTP_PORT=2222
JMIG_SFTP_USER=test
JMIG_SFTP_PASSWORD=testpw
JMIG_WEB_ROOT=/site
JMIG_SERVER_ROOT=/home/test
# Like IONOS: jmig reaches the DB through the temporary HTTP bridge.
# (For a direct connection instead: JMIG_DB_VIA=direct and JMIG_DB_HOST=127.0.0.1:33306)
JMIG_DB_VIA=http
JMIG_SKIP_AKEEBA=1
JMIG_NOTIFY=0
ENV
chmod 600 "$SITE_ENV"
echo "Rig ready: SFTP localhost:2222 (test/testpw), DB 127.0.0.1:33306, web http://localhost:8088"

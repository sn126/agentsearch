#!/bin/sh
# TEST-ONLY Samba: one share "docs", one account (astest / astest-pass). Credentials are fixed test values.
set -e
id astest >/dev/null 2>&1 || adduser -D -H astest
mkdir -p /srv/docs
chown astest /srv/docs
printf 'astest-pass\nastest-pass\n' | smbpasswd -a -s astest >/dev/null
exec smbd --foreground --no-process-group --debug-stdout

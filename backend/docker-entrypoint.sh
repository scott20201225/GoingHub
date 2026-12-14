#!/bin/sh
set -eu
# Leave engine selection to the launcher so legacy volumes get a first-login
# choice. Explicit WB_GATEWAY_ENGINE overrides are inherited unchanged.
export WB_DOCKER_UPGRADE=1
exec python -X utf8 -u /app/wb_upgrade.py --lan --accounts-dir /app/accounts --usage-dir /app/usage

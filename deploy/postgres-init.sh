#!/bin/sh
set -eu

exec psql -X --set ON_ERROR_STOP=1 --file "$(dirname "$0")/postgres-init.sql"

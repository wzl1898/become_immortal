#!/bin/sh
set -eu

psql --username "$POSTGRES_USER" --dbname postgres -v ON_ERROR_STOP=1 \
    -v story_password="$STORY_DB_PASSWORD" -v temporal_password="$TEMPORAL_DB_PASSWORD" <<'SQL'
CREATE USER become_immortal WITH PASSWORD :'story_password';
CREATE DATABASE become_immortal OWNER become_immortal;
CREATE USER temporal WITH PASSWORD :'temporal_password';
CREATE DATABASE temporal OWNER temporal;
CREATE DATABASE temporal_visibility OWNER temporal;
SQL

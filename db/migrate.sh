#!/bin/bash
set -e

DB_HOST="${DB_HOST:-mysql}"
DB_PORT="${DB_PORT:-3306}"
DB_USER="${DB_USER:-root}"
DB_PASSWORD="${DB_PASSWORD:-${MYSQL_ROOT_PASSWORD:-root}}"
DB_NAME="${DB_NAME:-grader_dev}"
FORCE_INIT="${FORCE_INIT:-false}"

export MYSQL_PWD="$DB_PASSWORD"

echo "==> [db-migrator] Waiting for MySQL server at ${DB_HOST}:${DB_PORT} to be ready..."
until mysqladmin ping -h "$DB_HOST" -P "$DB_PORT" -u "$DB_USER" --silent; do
  sleep 2
done

echo "==> [db-migrator] MySQL server is ready!"

echo "==> [db-migrator] Ensuring database '${DB_NAME}' exists..."
mysql -h "$DB_HOST" -P "$DB_PORT" -u "$DB_USER" -e "CREATE DATABASE IF NOT EXISTS \`${DB_NAME}\` CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci;"

# Check if tables already exist in the database
TABLE_COUNT=$(mysql -h "$DB_HOST" -P "$DB_PORT" -u "$DB_USER" -sN -e "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = '${DB_NAME}';")

if [ "$TABLE_COUNT" -eq 0 ] || [ "$FORCE_INIT" = "true" ]; then
  echo "==> [db-migrator] Applying init.sql to database '${DB_NAME}'..."
  mysql -h "$DB_HOST" -P "$DB_PORT" -u "$DB_USER" "$DB_NAME" < /app/init.sql
  echo "==> [db-migrator] Database '${DB_NAME}' initialized successfully!"
else
  echo "==> [db-migrator] Database '${DB_NAME}' already contains ${TABLE_COUNT} table(s). Skipping initialization."
  echo "==> [db-migrator] (Set FORCE_INIT=true to force re-running init.sql)"
fi

# every file must be safe to re-run
for migration in /app/migrations/*.sql; do
  echo "==> [db-migrator] Applying ${migration##*/}..."
  mysql -h "$DB_HOST" -P "$DB_PORT" -u "$DB_USER" "$DB_NAME" < "$migration"
done

# read-only user for mysqld-exporter. Never fatal: grading must not depend on monitoring
if [ -n "${MYSQLD_EXPORTER_PASSWORD:-}" ]; then
  EXPORTER_USER="${MYSQLD_EXPORTER_USER:-exporter}"
  if [[ ! $EXPORTER_USER =~ ^[A-Za-z0-9_-]+$ || ! $MYSQLD_EXPORTER_PASSWORD =~ ^[A-Za-z0-9_-]+$ ]]; then
    echo "==> [db-migrator] WARNING: MYSQLD_EXPORTER_USER/PASSWORD must be A-Z a-z 0-9 _ -, monitoring user skipped"
  elif [ "$EXPORTER_USER" = root ] || [ "$EXPORTER_USER" = "${APP_DB_USER:-grader}" ]; then
    echo "==> [db-migrator] WARNING: MYSQLD_EXPORTER_USER must be a dedicated user, monitoring user skipped"
  else
    echo "==> [db-migrator] Ensuring monitoring user '${EXPORTER_USER}'..."
    # through stdin: the password must not show up in the process list
    mysql -h "$DB_HOST" -P "$DB_PORT" -u "$DB_USER" <<SQL || echo "==> [db-migrator] WARNING: monitoring user setup failed"
CREATE USER IF NOT EXISTS '${EXPORTER_USER}'@'%' IDENTIFIED BY '${MYSQLD_EXPORTER_PASSWORD}' WITH MAX_USER_CONNECTIONS 3;
ALTER USER '${EXPORTER_USER}'@'%' IDENTIFIED BY '${MYSQLD_EXPORTER_PASSWORD}';
GRANT PROCESS, REPLICATION CLIENT ON *.* TO '${EXPORTER_USER}'@'%';
GRANT SELECT ON performance_schema.* TO '${EXPORTER_USER}'@'%';
SQL
  fi
fi

echo "==> [db-migrator] Migration finished."

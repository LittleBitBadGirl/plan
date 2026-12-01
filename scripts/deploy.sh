#!/usr/bin/env bash
# Выкатка планера на прод: только код.
#
# 24.11.2026 архив собирался «на глаз» и утащил на сервер локальную planner.db.
# Прод поднялся на тестовых данных, пришлось восстанавливаться из ночного бэкапа.
# Поэтому теперь: база, бэкапы, .env, venv, тикеты, логи и macOS-мусор (._*)
# в архив не попадают, а после распаковки скрипт проверяет, что базы в архиве нет.
#
# Запуск: scripts/deploy.sh  (нужен ключ ~/.ssh/id_ed25519_deploy)
set -euo pipefail

HOST="${HOST:-root@89.22.230.199}"
KEY="${KEY:-$HOME/.ssh/id_ed25519_deploy}"
DIR="${DIR:-/opt/projects/planner}"
SERVICE="${SERVICE:-planner}"

cd "$(dirname "$0")/.."

ARCHIVE="$(mktemp -t plan-deploy).tgz"
trap 'rm -f "$ARCHIVE"' EXIT

COPYFILE_DISABLE=1 tar -czf "$ARCHIVE" \
    --exclude='.git' \
    --exclude='.venv' \
    --exclude='.venv312' \
    --exclude='venv' \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    --exclude='.pytest_cache' \
    --exclude='.DS_Store' \
    --exclude='._*' \
    --exclude='*.db' \
    --exclude='*.db-wal' \
    --exclude='*.db-shm' \
    --exclude='planner.db*' \
    --exclude='backups' \
    --exclude='logs' \
    --exclude='tickets' \
    --exclude='uploads' \
    --exclude='data' \
    --exclude='.env' \
    .

if tar -tzf "$ARCHIVE" | grep -qE '(^|/)planner\.db'; then
    echo "В архиве оказалась база — выкатка остановлена." >&2
    exit 1
fi

echo "Архив: $(du -h "$ARCHIVE" | cut -f1), файлов: $(tar -tzf "$ARCHIVE" | wc -l | tr -d ' ')"

scp -q -i "$KEY" -o ConnectTimeout=20 "$ARCHIVE" "$HOST:/tmp/plan-deploy.tgz"

ssh -i "$KEY" "$HOST" "set -e
cd $DIR
tar -xzf /tmp/plan-deploy.tgz
python3 - <<'PY'
import os
removed = 0
for root, dirs, files in os.walk('.'):
    if '/.git' in root:
        continue
    for name in files:
        if name.startswith('._'):
            os.unlink(os.path.join(root, name))
            removed += 1
print('AppleDouble удалено:', removed)
PY
docker compose up -d --build $SERVICE"

echo "Готово. Проверка: ssh -i $KEY $HOST 'docker ps | grep task_planner'"

# Make.com backup (us2) — cron на Ubuntu

Скрипт `make_backup.py` (только stdlib, без `requests` — используется `urllib`) делает снапшот в `backups/<YYYY-MM-DD_HH-MM-SS>/` и коммитит в git.

Что бэкапится (по тимам):
- `scenarios/` — детали сценария + `blueprint` (+ draft) + список версий blueprint
- `data-stores/` — метаданные стора + **все записи** (`records`)
- `connections/` — только метаданные (секреты API не отдает — восстановить коннект можно только вручную)
- `variables.json` — team variables
- `index.json` — сводка по снапшоту

## 1. Токен Make

`https://us2.make.com/user/api` → создать токен со скоупами:
`scenarios:read`, `datastores:read`, `connections:read`, `teams:read`, `organizations:read`.

`teamId` искать не обязательно: запустите `--discover`, он покажет organizations/teams.

## 2. Установка на Ubuntu

```bash
sudo mkdir -p /opt/make-backup
sudo chown $USER:$USER /opt/make-backup
cd /opt/make-backup
git init          # или: git clone <ваш-приватный-репо> /opt/make-backup
cp /path/to/make_backup.py /path/to/.env.example /path/to/.gitignore ./
cp .env.example .env
nano .env         # вписать MAKE_API_TOKEN
python3 make_backup.py --check

`.gitignore` уже исключает `.env` из коммитов — токен в репозиторий не попадет.
Не забудьте скопировать `.gitignore` на сервер вместе со скриптом.
Если `.env` уже попал в коммит — удалите из индекса и перевыпустите токен

python3 make_backup.py --discover
python3 make_backup.py   # первый бэкап
```

Структура на сервере:

```
/opt/make-backup/
  make_backup.py
  .env
  backups/
    2026-12-02_03-00-00/
      index.json
      team_123_myteam/
        team.json
        scenarios/101_name.json
        data-stores/55_store.json
        connections/7_conn.json
        variables.json
    latest -> 2026-12-02_03-00-00
```

## 3. Cron

```bash
crontab -e
# вставить:
0 3 * * * /usr/bin/python3 /opt/make-backup/make_backup.py >> /var/log/make-backup.log 2>&1
```

Проверка: `grep -E "DONE|ERROR|WARN" /var/log/make-backup.log`.

## 4. Git push

Скрипт после бэкапа делает `git add -A && git commit && git push origin <current-branch>`.
Нужен deploy key с правом write в приватный репозиторий. Отключить: `GIT_PUSH=0` или `--no-git-push`.

## 5. Переменные

| Var | Default | Назначение |
|---|---|---|
| MAKE_API_TOKEN | — | обязательно |
| MAKE_BASE_URL | https://us2.make.com/api/v2 | зона |
| MAKE_TEAM_ID | empty=all | `123,456` |
| BACKUP_DIR | ./backups | куда складывать |
| RETENTION_DAYS | 30 | удаление старых снапшотов, 0=хранить все |
| DATASTORE_MAX_RECORDS | 0 | кап записей на стор |
| PAGE_LIMIT | 100 | пагинация |
# Установка RustApp Addon на Linux VPS

Понадобятся Linux VPS с доступом по SSH, Docker Engine с Compose v2, Git и OpenSSL. Сервер должен иметь исходящий доступ к реестрам контейнеров, источнику Python-пакетов и RustApp по HTTPS и WebSocket. Для установки нужен доступ к репозиторию и токен аккаунта RustApp с доступом к обслуживаемому проекту.

На VPS выполняйте команды из корня репозитория. `-f compose.yaml` явно выбирает конфигурацию с production-образом. PostgreSQL доступен внутри сети Compose, а веб-панель публикуется на `127.0.0.1:8000` VPS. Для доступа к панели достаточно SSH.

## Настройки и секреты

При первой установке выполните `cp .env.example .env`. Укажите в `.env` фактические `APP_RUSTAPP_PROJECT_ID` и `APP_MODERATION_SERVER_ID`.

На **новой установке** создайте два независимых пароля. При переносе существующей базы сохраните пароли её ролей и используйте те же значения в файлах секретов.

```sh
umask 077
mkdir -m 0700 secrets
openssl rand -hex 32 > secrets/postgres_password
openssl rand -hex 32 > secrets/app_db_password
touch secrets/app_rustapp_access_token
```

Впишите токен RustApp в `secrets/app_rustapp_access_token` через редактор. Каждый файл содержит одно значение. Затем задайте права для чтения секретов пользователями PostgreSQL и приложения внутри контейнеров.

```sh
chmod 0700 secrets
chmod 0444 secrets/postgres_password secrets/app_db_password secrets/app_rustapp_access_token
```

Compose монтирует каждый файл отдельно и выдаёт его только сервисам, которым он нужен. Права `0700` на родительский каталог закрывают доступ к этим файлам для других обычных пользователей VPS.

## Первый запуск

```sh
docker compose -f compose.yaml --profile tools build api
docker compose -f compose.yaml run --rm db-setup
docker compose -f compose.yaml run --rm migrate
docker compose -f compose.yaml up -d --wait api
curl -fsS http://127.0.0.1:8000/ready
```

`db-setup` дожидается PostgreSQL, создаёт `rustapp_app` и передаёт ему владение базой `rustapp_addon`. При повторном запуске пароль существующей роли сохраняется. `migrate` применяет миграции от имени этой роли. При ошибке подготовки или миграции остановитесь на этой команде и проверьте журнал. Ответ `/ready` при готовой панели содержит `{"status":"ready"}`.

На рабочем компьютере откройте туннель, подставив пользователя и адрес VPS.

```sh
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8000:127.0.0.1:8000 user@vps
```

Откройте [панель](http://127.0.0.1:8000/) и отключите автобаны в одноимённой карточке перед первым запуском обработчика. Настройка сохраняется в PostgreSQL для выбранного проекта. Затем на VPS запустите слушателя и обработчик.

```sh
docker compose -f compose.yaml up -d listener moderation
docker compose -f compose.yaml logs --tail 100 listener moderation
```

Проверьте в журнале подключение к RustApp, а в панели появление игроков и обновление очереди. Исследовательский сбор можно запустить отдельной командой `docker compose -f compose.yaml up -d research`.

## Обновление и резервные копии

Данные PostgreSQL находятся в томе `pgdata` проекта Compose. При обновлении сохраняйте имя проекта и том. Резервные копии храните вне checkout и копируйте на отдельное хранилище с ограниченным доступом.

1. Запишите Git-коммит текущего релиза. Переключитесь на выбранный новый коммит и соберите production-образ командой `docker compose -f compose.yaml --profile tools build api`.
2. Остановите `api`, `listener` и `moderation`, а также `research`, если он запущен, через `docker compose -f compose.yaml --profile tools stop api listener moderation research`.
3. Сделайте резервную копию. Проверьте код завершения `pg_dump` и возможность прочитать оглавление архива.

   ```sh
   umask 077
   mkdir -p "$HOME/rustapp-backups"
   backup="$HOME/rustapp-backups/rustapp-addon-$(date -u +%Y%m%dT%H%M%SZ).dump"
   docker compose -f compose.yaml exec -T db \
     pg_dump -U postgres -d rustapp_addon --format=custom > "$backup"
   docker compose -f compose.yaml exec -T db pg_restore --list < "$backup"
   ```

4. Выполните `docker compose -f compose.yaml run --rm migrate` и `docker compose -f compose.yaml up -d --wait api`. Проверьте `/ready`, затем запустите ранее работавшие фоновые сервисы и проверьте их журналы.

Если обновление сорвалось, остановите приложение и сохраните текущий том. Когда миграции изменили схему, подготовьте PostgreSQL в отдельном проекте Compose с помощью `docker compose -p rustapp-addon-restore -f compose.yaml run --rm db-setup`. Восстановите дамп до обновления в этот чистый том.

```sh
docker compose -p rustapp-addon-restore -f compose.yaml exec -T db \
  pg_restore -U postgres -d rustapp_addon --single-transaction < "$backup"
```

Переключитесь на записанный коммит предыдущего релиза, соберите образ и запустите API с `-p rustapp-addon-restore`. Проверьте `/ready` до запуска фоновых сервисов. Роли PostgreSQL хранятся отдельно от дампа, поэтому для восстановления также нужны файлы секретов.

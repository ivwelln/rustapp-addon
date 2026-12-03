# Установка RustApp Addon на Linux VPS

Понадобятся Linux VPS с доступом по SSH, Docker Engine с Compose v2, Git и OpenSSL. Сервер должен иметь исходящий доступ к реестрам контейнеров, источнику Python-пакетов и RustApp по HTTPS и WebSocket. Для установки нужен доступ к репозиторию и токен аккаунта RustApp с доступом к обслуживаемому проекту.

На VPS выполняйте команды из корня репозитория. `-f compose.yaml` явно выбирает конфигурацию с production-образом. PostgreSQL доступен внутри сети Compose, а веб-панель публикуется на `127.0.0.1:8000` VPS. Панель можно открыть через SSH-туннель или настроить [вход по домену через HTTPS](#доступ-через-https).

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

Чтобы открыть панель без домена, запустите SSH-туннель на рабочем компьютере, подставив пользователя и адрес VPS.

```sh
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8000:127.0.0.1:8000 user@vps
```

Откройте панель на [127.0.0.1:8000](http://127.0.0.1:8000/) через туннель или по настроенному HTTPS-адресу. Отключите автобаны в одноимённой карточке перед первым запуском обработчика. Настройка сохраняется в PostgreSQL для выбранного проекта. Затем на VPS запустите слушателя и обработчик.

```sh
docker compose -f compose.yaml up -d listener moderation
docker compose -f compose.yaml logs --tail 100 listener moderation
```

Проверьте в журнале подключение к RustApp, а в панели появление игроков и обновление очереди. Исследовательский сбор можно запустить отдельной командой `docker compose -f compose.yaml up -d research`.

## Доступ через HTTPS

1. Направьте DNS-запись поддомена на VPS и откройте входящие TCP-порты `80` и `443` для Caddy. Укажите в `.env` имя хоста, например `DASHBOARD_DOMAIN=dashboard.example.com`. Caddy выдаёт и продлевает TLS-сертификат и перенаправляет HTTP на HTTPS. [Документация Caddy](https://caddyserver.com/docs/automatic-https)
2. Создайте длинный уникальный пароль в менеджере паролей и получите его хеш командой ниже. Введите пароль по приглашению.

   ```sh
   docker run --rm -it caddy:2-alpine caddy hash-password
   ```

   Создайте `secrets/dashboard_users` с правами `0600`. Для каждого оператора добавьте отдельную строку с именем пользователя и хешем через пробел, например `operator $2a$…`. [Вход с паролем в Caddy](https://caddyserver.com/docs/caddyfile/directives/basic_auth)

3. Подключите конфигурацию HTTPS к уже подготовленной базе и запустите веб-прокси.

   ```sh
   docker compose -f compose.yaml -f compose.web.yaml up -d --wait web
   docker compose -f compose.yaml -f compose.web.yaml logs --tail 100 web
   ```

   Откройте адрес вида `https://dashboard.example.com` и введите имя пользователя и пароль в окне браузера. После входа доступны панель, обновления в реальном времени и настройки модерации.

Для смены пароля обновите хеш в `secrets/dashboard_users` и пересоздайте `web` через `docker compose -f compose.yaml -f compose.web.yaml up -d --force-recreate web`. При последующих обновлениях добавляйте `-f compose.web.yaml` в команды Compose, которые пересоздают `api`, чтобы он оставался доступен Caddy. Том `caddy_data` хранит TLS-сертификаты.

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

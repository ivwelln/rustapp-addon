# Установка RustApp Addon на Linux VPS

Понадобятся Linux VPS с доступом по SSH, Docker Engine с Compose v2, Git и OpenSSL. Сервер должен иметь исходящий доступ к реестрам контейнеров, источнику Python-пакетов и RustApp по HTTPS и WebSocket. Для установки нужен токен аккаунта RustApp с доступом к обслуживаемому проекту. Для уведомлений также нужен исходящий доступ к Telegram.

На VPS выполняйте команды из корня репозитория. `-f compose.yaml` выбирает конфигурацию с production-образом. Caddy обслуживает публичную панель по HTTPS. Любой посетитель может открыть мониторинг и менять ручной белый список, интервал проверок и состояние автобанов без входа. Эти же настройки доступны в локальной панели на `127.0.0.1:8000`. Вердикты редактируются в локальной панели через SSH-туннель. PostgreSQL доступен внутри сети Compose.

## Настройки и секреты

При первой установке выполните `cp .env.example .env`. Укажите в `.env` фактические `APP_RUSTAPP_PROJECT_ID` и `APP_MODERATION_SERVER_ID`. Для публичного доступа укажите имя хоста в `DASHBOARD_DOMAIN`, например `rustapp.example.com`. Добавьте DNS-запись на адрес VPS и откройте входящие TCP-порты 80 и 443. Caddy выпустит и будет обновлять сертификат. Порт 8000 привязан к локальному адресу VPS.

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

Для Telegram запишите токен бота в `secrets/app_telegram_bot_token` и задайте файлу права `0444`. Для управления ключами через HTTPS сгенерируйте отдельный секрет владельца командой `openssl rand -hex 32`. Сохраните его в менеджере паролей, а на сервере — в `.env` в строке `APP_TELEGRAM_ADMIN_TOKEN=<значение>` (права файла `0600`). Не публикуйте `.env` и полный вывод `docker compose config`. После изменения секрета пересоздайте `api` и `public-api`. Без секрета публичная выдача и отзыв ключей запрещены.

До миграции `0028` остановите старые воркеры `telegram` и `moderation`. Не смешивайте старые воркеры без авторизации с новой версией. После обновления всем, включая владельца, нужно [активировать индивидуальный ключ](../README.md#выдача-и-отзыв-доступа) в личном чате. Не используйте откат на публичную версию бота для восстановления доступа: он вернёт открытый доступ, а откат миграции удалит историю ключей.

## Первый запуск

```sh
docker compose -f compose.yaml build api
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

Откройте [локальную панель](http://127.0.0.1:8000/) и проверьте состояние автобанов. Настройка сохраняется в PostgreSQL для выбранного проекта. Запустите слушателя, обработчик и исследовательский сбор.

```sh
docker compose -f compose.yaml up -d listener moderation research
docker compose -f compose.yaml logs --tail 100 listener moderation research
```

Проверьте в журнале подключение к RustApp, а в панели появление игроков и обновление очереди. После настройки домена запустите веб-вход. При наличии токена бота запустите также Telegram.

```sh
docker compose -f compose.yaml up -d --wait web
docker compose -f compose.yaml up -d telegram
```

Откройте `https://<ваш домен>/` с телефона. Запрос к `/ready` должен давать `{"status":"ready"}`. Раздел Telegram обновляется при подписке или отписке.

## Настройка P01, P19 и Telegram на существующем хосте

Перед запуском новой версии примените миграции по `0029` включительно: `0028` вводит права доступа, `0029` — сохранение пауз между попытками активации. До обновления остановите старый `moderation`, чтобы он не продолжал отправлять баны по датам. Если на хосте собственный Caddyfile, добавьте `/api/dashboard/p01-tolerance`, `/api/dashboard/registration-batches` и `/api/dashboard/telegram-access` в список `path` у `@editor` для `PUT`, сохранив текущие ограничения доступа, TLS и дополнительные маршруты. Не заменяйте локальный файл шаблоном. После обновления образов `api`, `public-api`, `telegram` и `moderation` проверьте и перезагрузите конфигурацию Caddy. Если при редактировании изменился inode файла, пересоздайте `web`, чтобы обновить bind mount.

## Обновление и резервные копии

Данные PostgreSQL находятся в томе `pgdata` проекта Compose. При обновлении сохраняйте имя проекта и том. Резервные копии храните вне checkout и копируйте на отдельное хранилище с ограниченным доступом.

1. Запишите Git-коммит текущего релиза. Переключитесь на выбранный новый коммит и соберите production-образ командой `docker compose -f compose.yaml --profile tools build api`.
2. Остановите запущенные сервисы приложения через `docker compose -f compose.yaml --profile tools --profile hosting --profile telegram stop api public-api web listener moderation research telegram`.
3. Сделайте резервную копию. Проверьте код завершения `pg_dump` и возможность прочитать оглавление архива.

   ```sh
   umask 077
   mkdir -p "$HOME/rustapp-backups"
   backup="$HOME/rustapp-backups/rustapp-addon-$(date -u +%Y%m%dT%H%M%SZ).dump"
   docker compose -f compose.yaml exec -T db \
     pg_dump -U postgres -d rustapp_addon --format=custom > "$backup"
   docker compose -f compose.yaml exec -T db pg_restore --list < "$backup"
   ```

4. Выполните `docker compose -f compose.yaml run --rm migrate` и `docker compose -f compose.yaml up -d --wait api`. Проверьте `/ready`, затем запустите ранее работавшие `web` и фоновые сервисы. Проверьте их журналы.

Если обновление сорвалось, остановите приложение и сохраните текущий том. Когда миграции изменили схему, подготовьте PostgreSQL в отдельном проекте Compose с помощью `docker compose -p rustapp-addon-restore -f compose.yaml run --rm db-setup`. Восстановите дамп до обновления в этот чистый том.

```sh
docker compose -p rustapp-addon-restore -f compose.yaml exec -T db \
  pg_restore -U postgres -d rustapp_addon --single-transaction < "$backup"
```

Переключитесь на записанный коммит предыдущего релиза, соберите образ и запустите API с `-p rustapp-addon-restore`. Проверьте `/ready` до запуска фоновых сервисов. Роли PostgreSQL хранятся отдельно от дампа, поэтому для восстановления также нужны файлы секретов.

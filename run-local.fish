#!/usr/bin/env fish

cd (dirname (status filename)); or exit 1

set -l session_name JellyTrack-local
set -l mode all
if set -q argv[1]
    set mode "$argv[1]"
end

switch "$mode"
    case all
        if not command -q zellij
            echo 'Для общего запуска нужен Zellij. Можно запустить отдельно: django или worker.' >&2
            exit 1
        end
        if test "$ZELLIJ_SESSION_NAME" = "$session_name"
            echo "Сессия $session_name уже открыта."
            exit 0
        end
    case django worker beat
    case '*'
        echo 'Использование: fish run-local.fish [django|worker|beat]' >&2
        exit 2
end

# Подключаемся к базе проекта через локальный сокет PostgreSQL.
# Connect to the project database through the local PostgreSQL socket.
set -lx PGHOST "$PWD/.postgres"
set -lx PGPORT 55432
set -lx PGUSER (id -un)
set -lx PGDATABASE jellytrack
set -lx DJANGO_DEBUG 1
set -lx DJANGO_SECRET_KEY "$DJANGO_SECRET_KEY"

if not test -f "$PGHOST/data/PG_VERSION"
    echo 'Локальная база PostgreSQL не найдена в .postgres/data.' >&2
    exit 1
end

if not pg_ctl -D "$PGHOST/data" status >/dev/null
    pg_ctl -D "$PGHOST/data" -l "$PGHOST/postgres.log" \
        -o "-k '$PGHOST' -p $PGPORT -c listen_addresses=" -w start; or exit 1
end

if not set -q DJANGO_SECRET_KEY[1]; or test -z "$DJANGO_SECRET_KEY"
    set DJANGO_SECRET_KEY (uv run --locked python -c 'import secrets; print(secrets.token_urlsafe(48))')
    test -n "$DJANGO_SECRET_KEY"; or exit 1
end

uv run --locked python -m kinovuzol.local_credentials; or exit 1
if test "$mode" != django
    # Проверяем Redis с хоста, чтобы подтвердить доступность именно для Celery.
    # Check Redis from the host to confirm that Celery can reach it.
    function redis_ready
        uv run --locked python -c 'import os
from redis import Redis

for key, db in (("CELERY_BROKER_URL", 0), ("CELERY_RESULT_BACKEND", 1)):
    Redis.from_url(os.getenv(key, f"redis://127.0.0.1:6379/{db}"),
                   socket_connect_timeout=0.5, socket_timeout=0.5, retry_on_timeout=False).ping()' >/dev/null 2>&1
    end

    if not redis_ready
        if set -q CELERY_BROKER_URL[1]; or set -q CELERY_RESULT_BACKEND[1]
            echo 'Redis недоступен по адресу из переменных CELERY_BROKER_URL или CELERY_RESULT_BACKEND.' >&2
            exit 1
        end
        if not command -q podman
            echo 'Для запуска локального Redis нужен Podman.' >&2
            exit 1
        end
        if podman container exists jellytrack-redis
            podman start jellytrack-redis >/dev/null; or exit 1
        else
            podman run -d --name jellytrack-redis -p 127.0.0.1:6379:6379 \
                -v jellytrack-redis-data:/data docker.io/library/redis:8 \
                redis-server --appendonly yes >/dev/null; or exit 1
        end
        for attempt in (seq 1 15)
            if redis_ready
                break
            end
            sleep 0.3
        end
        if not redis_ready
            echo 'Redis не отвечает на 127.0.0.1:6379. Проверь журнал: podman logs jellytrack-redis' >&2
            exit 1
        end
    end
end

switch "$mode"
    case worker
        exec uv run --locked celery -A kinovuzol worker --loglevel=INFO --concurrency=2
    case beat
        exec uv run --locked celery -A kinovuzol beat --loglevel=INFO
    case django
        # По умолчанию сервер доступен только локально. Для webhook с другого устройства укажите LAN-адрес.
        # The server is local by default. Specify its LAN address for webhooks from another device.
        set -l bind_address 127.0.0.1
        if set -q JELLYTRACK_LOCAL_BIND[1]; and test -n "$JELLYTRACK_LOCAL_BIND"
            set bind_address "$JELLYTRACK_LOCAL_BIND"
        end
        exec uv run --locked python manage.py runserver "$bind_address:8001"
    case all
        if zellij list-sessions --no-formatting 2>/dev/null | string match -qr "^$session_name( |\$)"
            exec zellij attach "$session_name"
        end
        # Завершённые сессии не восстанавливаем: вкладки берём из текущей раскладки.
        # Start from the current layout instead of restoring tabs from a closed session.
        exec zellij --session "$session_name" --new-session-with-layout "$PWD/run-local.kdl" \
            options --session-serialization false
end

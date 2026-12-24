#!/bin/bash
set -e

# The app runs as UID 10001. A volume made by an older image belongs to root,
# and uploads would fail one by one; say so now, with the command that fixes it.
for dir in /app/media /app/data /app/staticfiles; do
    [ -d "$dir" ] || continue
    if [ ! -w "$dir" ] || [ -n "$(find "$dir" -type d ! -writable -print -quit)" ]; then
        echo "Jackil runs as user $(id -u), which cannot write to $dir." >&2
        echo "Fix the volume once, then start again:" >&2
        echo "  docker compose run --rm --no-deps -u root --entrypoint chown web -R $(id -u):$(id -g) $dir" >&2
        exit 1
    fi
done

# Prepare the app on boot: apply migrations and gather static files
# (WhiteNoise serves them from STATIC_ROOT under gunicorn).
python manage.py migrate --noinput
python manage.py createcachetable
python manage.py collectstatic --noinput

exec "$@"

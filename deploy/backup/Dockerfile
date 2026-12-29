# Optional: the backup container with tools for encryption (age) and off-server copies (rclone, ssh).
#   docker build -t fraud-backup deploy/backup    then set BACKUP_IMAGE=fraud-backup in .env
# Keep the Postgres version equal to the one in docker-compose.yml: pg_dump must not be older than the server.
FROM postgres:16-alpine
RUN apk add --no-cache age rclone openssh-client-default

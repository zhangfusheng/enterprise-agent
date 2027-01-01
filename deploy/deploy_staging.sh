#!/usr/bin/env bash
set -euo pipefail

cd /opt/ea-staging
: "${EA_IMAGE:?EA_IMAGE is required}"

# Only one deployment at a time.
exec 9>.deploy.lock
flock -w 600 9

compose() {
  docker compose -p ea-staging --env-file .env -f compose.staging.yaml "$@"
}

echo "== Deploying $EA_IMAGE"
echo "$EA_IMAGE" > image.next
docker pull "$EA_IMAGE"
compose up -d --wait --wait-timeout 180

echo "== Enable staging frontend"
test -s dist/index.html
sudo cp nginx.staging.conf /etc/nginx/sites-available/ea-staging
sudo ln -sfn /etc/nginx/sites-available/ea-staging /etc/nginx/sites-enabled/ea-staging
sudo nginx -t
sudo systemctl reload nginx

echo "== Smoke test"
if BASE_URL=http://127.0.0.1:18000 bash smoke_test.sh \
  && curl -fsS --noproxy '*' http://127.0.0.1:18080/ | grep -q 'Trace' \
  && curl -fsS --noproxy '*' http://127.0.0.1:18080/ready | grep -q '"status":"ready"'; then
  mv image.next image.current
  echo "== Deployed $EA_IMAGE"
else
  echo "== Smoke test failed, recent logs:" >&2
  compose logs --no-color --tail 80 >&2
  exit 1
fi
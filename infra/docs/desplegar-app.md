# Desplegar la app en una VM creada por Terraform (DEV o PROD)

`terraform apply` deja la VM con lo que en DEV se hizo a mano el 2026-12-09
(`modules/compute/cloud-init.yaml.tftpl`):

- Ubuntu 24.04 aarch64, Python 3.12 (+ venv/dev, build-essential, libpq-dev),
  Node 24, Nginx, git.
- `iptables`: puerto 80 abierto (la imagen de OCI solo deja SSH).
- `/srv/erp` del usuario `ubuntu`; `~/.ssh/config` con los alias
  `github-nucleo` / `github-lazzar` y `github.com` en `known_hosts`.
- Nginx por host (`api_hostname` → Django :8000, `web_hostname` → Next
  :3000, `/healthz/` para el LB en el server por defecto).
- `erp-api.service` y `erp-web.service` instalados y habilitados; no
  arrancan hasta que exista el código (`ConditionPathExists`).
- DEV: PostgreSQL 17 local con `pg_trgm`, `pgcrypto` y `uuid-ossp` en
  `template1`. PROD: solo el cliente 17 (`psql`, `pg_dump`).

cloud-init corre **solo al crear la VM**. Cambiar la plantilla no toca una
VM existente; para reconstruirla: `terraform apply -replace='module.erp.module.compute.oci_core_instance.app[0]'`
(`app[1]` para la VM 2 de PROD).

En PROD hay 2 VMs detrás del LB y la configuración también trae:

- `real_ip` en Nginx: Django recibe en `X-Forwarded-For` solo la IP real
  del cliente (el LB la agrega al final; solo se confía en la subred del LB).
- `/webz/`: health check de Next para el backend set `bs-web`.
- `/run/erp/drain`: si existe, `/healthz/` y `/webz/` responden 503 y el LB
  saca la VM de rotación antes de reiniciarla (despliegue VM por VM).

Los pasos de abajo describen DEV. El despliegue de PROD (runner, releases,
secretos desde Vault) se define en la Fase 5 del diseño.

Lo que lleva secretos queda fuera de Terraform (quedaría en el state):
deploy keys, `.env` y la contraseña de la base. Pasos:

## 1. Entrar a la VM

OCI Bastion → *Create session* → **SSH port forwarding** a la IP privada de
la VM, puerto 22 (las sesiones *Managed SSH* se borraban solas en DEV). Con
el túnel abierto (`-L 2222:<ip-privada>:22`):

```bash
ssh -p 2222 -i <llave> ubuntu@localhost
```

## 2. Deploy keys y código

Copia las llaves de solo lectura a `~/.ssh/github_nucleo` y
`~/.ssh/github_lazzar` (`chmod 600`), y clona:

```bash
cd /srv/erp
git clone git@github-nucleo:DISTinTheHouse/nucleo-erp.git
git clone git@github-lazzar:LuisChavezz/lazzar-erp.git
```

## 3. Base de datos

**DEV (local):**
```bash
sudo -u postgres psql -c "CREATE ROLE erp_dev LOGIN PASSWORD '<contraseña>';"
sudo -u postgres psql -c "CREATE DATABASE erp_dev OWNER erp_dev;"
```

**PROD (gestionada):** IP en la salida `db_private_ip`; usuario admin
`erpadmin` con la contraseña del secreto de Vault. Crea un usuario de la app
en lugar de usar el admin:
```bash
psql "host=<db_private_ip> user=erpadmin dbname=postgres sslmode=require" \
  -c "CREATE ROLE erp_app LOGIN PASSWORD '<contraseña>';" \
  -c "CREATE DATABASE erp OWNER erp_app;"
psql "host=<db_private_ip> user=erpadmin dbname=erp sslmode=require" \
  -c "CREATE EXTENSION IF NOT EXISTS pg_trgm;" \
  -c "CREATE EXTENSION IF NOT EXISTS pgcrypto;" \
  -c 'CREATE EXTENSION IF NOT EXISTS "uuid-ossp";' \
  -c "CREATE EXTENSION IF NOT EXISTS pg_stat_statements;"
```

## 4. `.env` de Django (`/srv/erp/nucleo-erp/.env`, `chmod 600`)

Plantilla completa en [levantar-django-dev.md](levantar-django-dev.md).
Lo que cambia por ambiente:

| Variable | DEV | PROD |
|---|---|---|
| `ENVIRONMENT` | `development` | `production` (activa redirect HTTPS, HSTS y cookies `Secure`) |
| `ALLOWED_HOSTS` | `localhost,dev-api.portal-lazzar.com` | `localhost,<api_hostname>` |
| Base | `USE_REMOTE_DB=False` + `LOCAL_POSTGRES_*` | `USE_REMOTE_DB=True` + `DATABASE_URL=postgres://erp_app:<pass>@<db_private_ip>:5432/erp` (Django fuerza SSL) |
| `FRONTEND_ORIGINS_EXTRA` | `https://dev.portal-lazzar.com` | `https://<web_hostname>` |
| `FACTURAMA_BASE_URL` | sandbox | producción |
| `FIELD_ENCRYPTION_KEYS` | la de producción si restauras su dump | la de producción |

`ENVIRONMENT=production` activa `SECURE_SSL_REDIRECT`; funciona detrás del
LB porque el LB siempre manda `X-Forwarded-Proto` (no se puede desactivar)
y Django lo lee con `SECURE_PROXY_SSL_HEADER`. El health check del LB entra
por HTTP directo a la VM: el server por defecto de Nginx le pone
`X-Forwarded-Proto: https` solo en `/healthz/` para que Django responda 200
y no 301.

## 5. `.env.production.local` de Next (`/srv/erp/lazzar-erp/`, `chmod 600`)

```dotenv
NEXTAUTH_URL=https://<web_hostname>
NEXTAUTH_SECRET=<openssl rand -base64 32>
NEXT_PUBLIC_API_URL=https://<api_hostname>/api/v1
NEXT_PUBLIC_NGROK_BASE_URL=https://<subdominio>.ngrok-free.dev
NGROK_API_TOKEN=<token>
```

## 6. Construir y arrancar

```bash
cd /srv/erp/nucleo-erp
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python manage.py migrate
.venv/bin/python manage.py collectstatic --noinput

cd /srv/erp/lazzar-erp
npm ci && npm run build

sudo systemctl start erp-api erp-web
curl -s http://127.0.0.1:8000/healthz/
curl -sI http://127.0.0.1:3000/auth/login | head -1
curl -s -H "Host: <api_hostname>" http://127.0.0.1/healthz/
```

## 7. Actualizar

```bash
cd /srv/erp/nucleo-erp && git pull && .venv/bin/pip install -r requirements.txt \
  && .venv/bin/python manage.py migrate && .venv/bin/python manage.py collectstatic --noinput \
  && sudo systemctl reload erp-api
cd /srv/erp/lazzar-erp && git pull && npm ci && npm run build && sudo systemctl restart erp-web
```

En PROD, `migrate` es deliberado (como hoy con el job `migrate_production`):
respalda antes y nunca lo automatices en el arranque del servicio.

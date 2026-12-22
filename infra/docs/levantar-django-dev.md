# Levantar Django en la VM de DEV

> Para una VM nueva creada por Terraform, cloud-init ya hace los pasos de sistema (paquetes, Node, iptables, systemd, Nginx); la secuencia corta está en [desplegar-app.md](desplegar-app.md). Esta guía queda como referencia de lo que se hizo a mano en DEV.

VM: Ubuntu 24.04 aarch64 (A1), código en `/srv/erp/nucleo-erp`, PostgreSQL 17
local en la VM (DEV no usa la base gestionada; esa es solo para PROD).

## 0. Clonar el repo (deploy key)

Llave SSH de solo lectura del repo (*Settings → Deploy keys* en GitHub) en
`~/.ssh/github_nucleo`, y un alias para usarla:

```bash
cat >> ~/.ssh/config <<'CFG'
Host github-nucleo
  HostName github.com
  User git
  IdentityFile ~/.ssh/github_nucleo
CFG
sudo mkdir -p /srv/erp && sudo chown ubuntu:ubuntu /srv/erp
cd /srv/erp && git clone git@github-nucleo:DISTinTheHouse/nucleo-erp.git
```

## 1. Paquetes del sistema

`runtime.txt` pide `python-3.12`, que es el Python de Ubuntu 24.04. Todas las
dependencias de `requirements.txt` (psycopg, cryptography, pillow, rpds-py…)
tienen wheels para aarch64; las de compilación quedan como respaldo.

```bash
sudo apt update
sudo apt install -y python3.12-venv python3.12-dev build-essential libpq-dev
```

## 2. Base de datos

La migración espera `pg_trgm` (índices `gin_trgm_ops`) y ninguna migración la
crea. Créala antes de migrar:

```bash
sudo -u postgres psql -d erp_dev -c "CREATE EXTENSION IF NOT EXISTS pg_trgm;"
sudo -u postgres psql -d erp_dev -c "CREATE EXTENSION IF NOT EXISTS pgcrypto;"
sudo -u postgres psql -d erp_dev -c 'CREATE EXTENSION IF NOT EXISTS "uuid-ossp";'
```

**Datos:** el catálogo de permisos (`seguridad.Permiso`), los roles y los
usuarios solo existen en la base, no hay fixture. Una base recién migrada
arranca, pero nadie tendrá permisos útiles. Para un DEV usable, restaura un
dump de Supabase en vez de migrar en vacío:

```bash
# desde una máquina con acceso a Supabase (pooler de SESIÓN, puerto 5432)
pg_dump "$SUPABASE_URL" --schema=public --no-owner --no-privileges -Fc -f erp.dump
# en la VM
pg_restore --no-owner --role=erp_dev -d erp_dev erp.dump
```

El dump trae datos personales: no lo dejes en el repo ni en el bucket público.

## 3. Variables de entorno

`python-decouple` lee `/srv/erp/nucleo-erp/.env` (ya está en `.gitignore`).

**Ojo:** `DATABASE_URL` solo se usa con `USE_REMOTE_DB=True`, y en ese caso
fuerza SSL (`ssl_require=True`), que el PostgreSQL local no tiene. Para la
base local se usan las variables `LOCAL_POSTGRES_*` con `USE_REMOTE_DB=False`.

```dotenv
# --- núcleo ---
SECRET_KEY=<genera: python -c "import secrets;print(secrets.token_urlsafe(50))">
DEBUG=False
ENVIRONMENT=development
ALLOWED_HOSTS=localhost,127.0.0.1,10.0.2.22,<dominio-o-ip-del-lb>

# --- base local ---
USE_REMOTE_DB=False
LOCAL_POSTGRES_DB_HOST=127.0.0.1
LOCAL_POSTGRES_DB_PORT=5432
LOCAL_POSTGRES_DB_NAME=erp_dev
LOCAL_POSTGRES_DB_USER=erp_dev
LOCAL_POSTGRES_DB_PASSWORD=<contraseña>
LOCAL_POSTGRES_SSLMODE=disable

# --- cookies / proxy (ver nota de HTTPS abajo) ---
AUTH_COOKIE_SECURE=True
SESSION_COOKIE_SECURE=True
CSRF_COOKIE_SECURE=True
USE_X_FORWARDED_HOST=True
SECURE_SSL_REDIRECT=False

# --- origen del front de DEV (https exacto, separados por coma) ---
FRONTEND_ORIGINS_EXTRA=https://dev.<dominio>

# --- cifrado de tokens (#850). Opcional; sin ella deriva de SECRET_KEY.
#     Si restauras un dump de producción, usa LA MISMA que producción o los
#     tokens cifrados (Gmail/Drive) no se podrán leer.
FIELD_ENCRYPTION_KEYS=

# --- integraciones (vacías = desactivadas) ---
FACTURAMA_BASE_URL=https://apisandbox.facturama.mx
FACTURAMA_USERNAME=
FACTURAMA_PASSWORD=
FACTURAMA_EMPRESA_CODIGO=
OPENAI_API_KEY=
GOOGLE_DRIVE_CLIENT_ID=
GOOGLE_DRIVE_CLIENT_SECRET=
GOOGLE_DRIVE_REDIRECT_URI=
SYNCFY_BASE_URL=
SYNCFY_APIKEY=
SYNCFY_WEBHOOK_SIGNATURE_KEY=
# Rastreo DHL (EC-1120, DOCS/integraciones/dhl.md); key vacía = "rastreo no configurado".
# DHL_BASE_URL es la URL completa del endpoint. DHL_API_SECRET no hace falta.
DHL_API_KEY=
DHL_BASE_URL=https://api-eu.dhl.com/track/shipments

# --- correo (2FA por email) ---
EMAIL_HOST=smtp.gmail.com
EMAIL_PORT=587
EMAIL_USE_TLS=True
EMAIL_HOST_USER=
EMAIL_HOST_PASSWORD=
DEFAULT_FROM_EMAIL=
```

```bash
chmod 600 /srv/erp/nucleo-erp/.env
```

### Dos cosas del código que bloquean el login desde el front

1. **HTTPS obligatorio.** Las cookies de auth son `SameSite=None`, y el
   navegador rechaza `SameSite=None` sin `Secure`. Sin un listener 443 con
   certificado en el LB, la API responde pero el login del front no se
   sostiene. Para probar solo la API (Swagger, curl) basta HTTP.
2. **Origen del front.** `FRONTEND_ORIGINS` (CORS, CSRF y
   `OriginEnforcedJWTCookieAuthentication`) trae fijos Vercel y `localhost`;
   el dominio del front de DEV va en `FRONTEND_ORIGINS_EXTRA`.

## 4. venv, dependencias, migrate, collectstatic

```bash
cd /srv/erp/nucleo-erp
python3.12 -m venv /srv/erp/nucleo-erp/.venv
/srv/erp/nucleo-erp/.venv/bin/pip install --upgrade pip wheel
/srv/erp/nucleo-erp/.venv/bin/pip install -r requirements.txt

/srv/erp/nucleo-erp/.venv/bin/python manage.py check
/srv/erp/nucleo-erp/.venv/bin/python manage.py migrate
/srv/erp/nucleo-erp/.venv/bin/python manage.py collectstatic --noinput
# solo con base vacía:
/srv/erp/nucleo-erp/.venv/bin/python manage.py populate_sat_catalogs
/srv/erp/nucleo-erp/.venv/bin/python manage.py createsuperuser
```

## 5. Probar gunicorn a mano

El módulo WSGI es `ERP.wsgi:application` (el mismo que usa `render.yaml`).

```bash
cd /srv/erp/nucleo-erp
/srv/erp/nucleo-erp/.venv/bin/gunicorn ERP.wsgi:application --bind 127.0.0.1:8000 --workers 2
# en otra terminal:
curl -s http://127.0.0.1:8000/healthz/     # {"ok": true}
```

## 6. Servicio systemd

`/etc/systemd/system/erp-api.service`:

```ini
[Unit]
Description=ERP Lazzar API (gunicorn)
After=network-online.target postgresql.service
Wants=network-online.target

[Service]
Type=simple
User=ubuntu
Group=ubuntu
WorkingDirectory=/srv/erp/nucleo-erp
ExecStart=/srv/erp/nucleo-erp/.venv/bin/gunicorn ERP.wsgi:application \
    --bind 127.0.0.1:8000 \
    --workers 3 \
    --timeout 120 \
    --access-logfile - \
    --error-logfile -
ExecReload=/bin/kill -s HUP $MAINPID
Restart=on-failure
RestartSec=5
KillMode=mixed
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now erp-api
systemctl status erp-api
journalctl -u erp-api -f
```

Workers: `2 × OCPU − 1` = 3 con 2 OCPU es un punto de partida. `--timeout
120` cubre reportes y fusiones de PDF; el LB corta a los 300 s.

## 7. Firewall de la imagen de Ubuntu en OCI

Las imágenes de Ubuntu de OCI traen reglas de `iptables` que rechazan todo
excepto SSH, aunque la NSG lo permita. Para que el LB llegue a Nginx:

```bash
sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 80 -j ACCEPT
sudo netfilter-persistent save
```

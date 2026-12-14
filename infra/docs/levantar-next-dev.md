# Levantar el frontend (Next.js) y Nginx en la VM de DEV

> Para una VM nueva creada por Terraform, cloud-init ya hace los pasos de sistema (paquetes, Node, iptables, systemd, Nginx); la secuencia corta está en [desplegar-app.md](desplegar-app.md). Esta guía queda como referencia de lo que se hizo a mano en DEV.

Frontend `lazzar-erp` (Next 16.4, next-auth 4.24) en la misma VM que Django.

## Por qué dos dominios y no `/api` en el mismo origen

Django y Next se pisan en rutas que ambos usan:

| Ruta | Django | Next |
|---|---|---|
| `/` | login del Core (`LoginView`) | home de la app |
| `/api/auth/*` | auth_kit (`login/`, `logout/`, `token/refresh/`, `user/`, MFA) | next-auth (`session`, `csrf`, `callback/credentials`…) |
| `/api/*` | `/api/v1/*`, `/api/docs/`, `/api/schema/`, `/api/receive-scan/` | Route Handlers (`/api/embroidery-images`, `/api/quotes/*/send-email`, …) |

Además el front está construido para un backend en **otro origen**: la cookie
de auth vive en el dominio del backend, `NEXT_PUBLIC_API_URL` es una URL
absoluta y Django valida el `Origin` contra `FRONTEND_ORIGINS`. Por eso Nginx
separa por **nombre de host**, igual que hoy en Vercel:

- `dev-api.portal-lazzar.com` → Django (todo)
- `dev.portal-lazzar.com` → Next (todo)

Ambos registros DNS apuntan a la IP pública del LB.

## 1. Node 24

`package.json` pide `"node": "24.x"` y `.npmrc` tiene `engine-strict=true`:
con Node 22 `npm ci` falla.

```bash
curl -fsSL https://deb.nodesource.com/setup_24.x | sudo -E bash -
sudo apt-get install -y nodejs
node -v    # v24.x
npm -v     # >= 10 (el repo fija npm@11.6.2 en packageManager)
```

## 2. Clonar

Gestor: **npm** (`package-lock.json`). Rama por defecto: `master`.

```bash
cat >> ~/.ssh/config <<'CFG'
Host github-lazzar
  HostName github.com
  User git
  IdentityFile ~/.ssh/github_lazzar
CFG
cd /srv/erp && git clone git@github-lazzar:LuisChavezz/lazzar-erp.git
```

## 3. Variables

Las `NEXT_PUBLIC_*` se **incrustan en el build**: cambiarlas exige volver a
correr `npm run build`. Next carga `.env.production.local` en `next build` y
`next start`; ya está en `.gitignore` (`.env*`).

`/srv/erp/lazzar-erp/.env.production.local`:

```dotenv
NEXTAUTH_URL=https://dev.portal-lazzar.com
NEXTAUTH_SECRET=<openssl rand -base64 32>
NEXT_PUBLIC_API_URL=https://dev-api.portal-lazzar.com/api/v1

# Servidor de arte de bordado (hasta migrar a Object Storage)
NEXT_PUBLIC_NGROK_BASE_URL=https://<subdominio>.ngrok-free.dev
NGROK_API_TOKEN=<token>
```

```bash
chmod 600 /srv/erp/lazzar-erp/.env.production.local
```

`NEXTAUTH_SECRET` debe ser estable: si cambia, todas las sesiones se
invalidan. `authorize()` llama a `GET /api/auth/user/` del backend **desde
el servidor de Next**, con la misma `NEXT_PUBLIC_API_URL`: sale por el NAT y
entra por el LB, así que el LB debe aceptar ese tráfico (ya acepta
0.0.0.0/0 en 443).

## 4. Instalar y construir

```bash
cd /srv/erp/lazzar-erp
npm ci
npm run build
```

No hace falta `output: "standalone"`: `next start` usa `node_modules` del
propio repo. Standalone conviene cuando el build se haga en CI y se copie
solo el artefacto a la VM (cambio de `next.config.ts`, para después).

## 5. systemd

`/etc/systemd/system/erp-web.service`:

```ini
[Unit]
Description=ERP Lazzar Web (Next.js)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=ubuntu
Group=ubuntu
WorkingDirectory=/srv/erp/lazzar-erp
Environment=NODE_ENV=production
ExecStart=/srv/erp/lazzar-erp/node_modules/.bin/next start -p 3000 -H 127.0.0.1
Restart=on-failure
RestartSec=5
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now erp-web
curl -sI http://127.0.0.1:3000/auth/login | head -1
```

## 6. Nginx

`/etc/nginx/sites-available/erp` (el LB termina TLS y habla HTTP :80 con la
VM):

```nginx
# Esquema real del cliente: el que manda el LB, o el de esta conexión.
map $http_x_forwarded_proto $erp_proto {
    default $http_x_forwarded_proto;
    ""      $scheme;
}

upstream erp_api { server 127.0.0.1:8000; keepalive 16; }
upstream erp_web { server 127.0.0.1:3000; keepalive 16; }

# Health check del LB (llega con Host = IP) y cualquier host desconocido.
server {
    listen 80 default_server;
    server_name _;

    location = /healthz/ {
        proxy_pass http://erp_api;
        proxy_set_header Host localhost;
    }
    location / { return 444; }
}

# API (Django): todo el host.
server {
    listen 80;
    server_name dev-api.portal-lazzar.com;

    client_max_body_size 25m;

    location /static/ {
        alias /srv/erp/nucleo-erp/staticfiles/;
        expires 30d;
        access_log off;
    }

    location / {
        proxy_pass http://erp_api;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $erp_proto;
        proxy_read_timeout 120s;
    }
}

# Web (Next): todo el host.
server {
    listen 80;
    server_name dev.portal-lazzar.com;

    client_max_body_size 25m;

    location /_next/static/ {
        proxy_pass http://erp_web;
        expires 365d;
        access_log off;
    }

    location / {
        proxy_pass http://erp_web;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $http_connection;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $erp_proto;
        proxy_read_timeout 120s;
    }
}
```

```bash
sudo ln -sf /etc/nginx/sites-available/erp /etc/nginx/sites-enabled/erp
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t && sudo systemctl reload nginx
curl -s -H "Host: dev-api.portal-lazzar.com" http://127.0.0.1/healthz/
```

`ALLOWED_HOSTS` del `.env` de Django debe incluir `dev-api.portal-lazzar.com` y
`localhost` (el health check entra con `Host: localhost`).

## 7. Lo que falta para que el login funcione

1. **Dominio + certificado** en el LB (listener 443). Sin HTTPS el navegador
   descarta las cookies `SameSite=None` del backend.
2. **Origen del front en Django:** en el `.env` de nucleo-erp agrega
   `FRONTEND_ORIGINS_EXTRA=https://dev.portal-lazzar.com` y reinicia `erp-api`. Suma
   ese origen a CORS, CSRF y la validación de `Origin` de las escrituras por
   cookie. Solo acepta orígenes `https://` exactos (sin comodín, ruta ni
   barra final); un valor inválido detiene el arranque.

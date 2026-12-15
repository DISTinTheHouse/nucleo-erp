# Infraestructura OCI del ERP Lazzar (Terraform)

Código de la plataforma en Oracle Cloud que reemplaza Vercel + Supabase.
Autocontenido: no depende de nada fuera de `infra/`, así que puede moverse a
un repo propio (`lazzar-infra`) copiando la carpeta.

```
infra/
├── modules/
│   ├── iam/              compartments LAZZAR-ERP > DEV/PROD, ERP-Admins/ERP-Devs, política raíz, presupuesto
│   ├── network/          VCN, IGW, NAT, Service Gateway, 3 subredes, rutas; security lists VACÍAS
│   ├── nsg/              NSG lb / app / db encadenadas (internet→LB 80/443 → app :80 → db :5432)
│   ├── compute/          VM A1 privada (Ubuntu 24.04) con bootstrap completo en cloud-init + OCI Bastion
│   ├── lb/               LB flexible público; 443 con certificado, 80 → redirect (o solo 80 sin cert)
│   ├── database/         OCI Database with PostgreSQL 17 gestionada + configuración (pg_stat_statements)
│   ├── storage/          bucket privado versionado (+ bucket de respaldos en PROD) + usuario S3 opcional
│   ├── security/         Vault + llave HSM, contraseña de la base generada por Vault, dynamic group y política (PROD)
│   ├── observability/    alertas por correo, logs del LB y alarmas (PROD)
│   ├── waf/              WAF en el LB: límite en /api/auth/ y reglas OWASP (PROD)
│   ├── runner/           VM de despliegue en la subred ops (PROD)
│   └── erp-environment/  compone todo lo anterior = un ambiente
├── envs/
│   ├── global/           una vez por tenancy (región home): usa modules/iam
│   ├── dev/              10.0.0.0/16, 1 VM, PostgreSQL local en la VM (sin base gestionada)
│   └── prod/             10.1.0.0/16, 2 VMs + PostgreSQL de 2 nodos (HA), subred ops, Vault, WAF, alarmas
└── docs/
    ├── plan-prod-resource-manager.md  correr y revisar el plan completo de PROD (sin aplicar)
    ├── bloqueo-respaldos-inmutables.md validaciones y pasos para bloquear los dumps (irreversible)
    ├── importar-dev.md            adoptar lo creado a mano + Resource Manager
    ├── desplegar-app.md           después del apply: llaves, .env, build y arranque (DEV y PROD)
    ├── levantar-django-dev.md     detalle de Django en DEV (plantilla .env completa)
    ├── levantar-next-dev.md       detalle de Next y Nginx por host
    ├── certificado-https.md       certificado Let's Encrypt (RSA) para el LB y su renovación
    └── almacenamiento-archivos.md dónde viven hoy los archivos y cómo pasar a Object Storage
```

DEV y PROD llaman el **mismo** módulo `erp-environment`; solo cambian CIDR,
tamaños y retenciones en su `main.tf`. Lo que difiere por persona o secreto
(OCIDs, llaves SSH, contraseña) son variables. Lo exclusivo de PROD (2 VMs,
subred ops, Vault, WAF, alarmas, runner) se enciende con variables cuyo
valor por defecto deja DEV igual que antes.

## Topología

```
Internet ──443/80──▶ [nsg-lb] LB flexible (subred pública 10.x.1.0/24)
                          │ :80
                          ▼
                     [nsg-app] VM A1 (subred app 10.x.2.0/24, sin IP pública)
                      Nginx ─ api_hostname → gunicorn :8000 (Django)
                            └ web_hostname → next start :3000
                          │ :5432                 │ NAT: 80/443/587 salientes
                          ▼                       │ SGW: Object Storage
                     [nsg-db] PostgreSQL gestionado (subred db 10.x.3.0/24)
SSH: OCI Bastion (endpoint privado en la subred app) → VM :22
```

PROD (HA aprobada el 14 dic 2026; solo Monterrey, que tiene 1 AD y 3 fault
domains; nada en otra región):

```
Internet ──443/80──▶ WAF + LB (IP reservada, 10–100 Mbps)
                      ├ host api → bs-api (/healthz/)  ┐
                      ├ host erp → bs-web (/webz/)     ├─▶ VM app 1 (FD-1) y VM app 2 (FD-2)
                      └ /.well-known/acme-challenge/ → bs-acme (solo VM 1, certbot)
VMs ──:5432──▶ PostgreSQL 17, 2 nodos en FDs distintos, failover automático
Subred ops 10.1.4.0/24: runner de despliegue (FD-3) y endpoint del Bastion
VMs ──instance principal──▶ Vault (secretos erp-prod-app-*), erp-prod-files, erp-prod-backups
erp-prod-backups: dumps inmutables 35 días (WORM); alertas por correo si se borra
la base o un bucket, o se programa el borrado del Vault; avisos de Oracle
```

- Las security lists quedan sin reglas (incluida la por defecto, que OCI crea
  con SSH 22 abierto a internet). Todo el tráfico lo deciden las NSG, y cada
  salto solo acepta a la NSG anterior, no a un CIDR.
- La base no tiene ruta a internet (solo Service Gateway).
- DEV está en `mx-monterrey-1` (un solo AD). PROD solo acepta
  `mx-monterrey-1` (`region` y `home_region` lo validan).
- Nginx separa por host: `api_hostname` → Django, `web_hostname` → Next
  (Django y Next comparten `/` y `/api/auth/*`, no caben en un mismo host).
- DEV: PostgreSQL 17 dentro de la VM. PROD: OCI Database with PostgreSQL.

## Uso

Requisitos: Terraform **1.5.x** (lo que soporta Resource Manager) y, en
local, `~/.oci/config` con una llave API.

```bash
# 1. Una vez por tenancy (admin de la tenancy)
cd infra/envs/global
cp terraform.tfvars.example terraform.tfvars   # editar
terraform init && terraform plan

# 2. Cada ambiente
cd ../dev
cp terraform.tfvars.example terraform.tfvars   # compartment_ocid = salida DEV de global
terraform init && terraform plan
```

Para guardar el state fuera de tu máquina usa `backend.tf.example` (bucket
`erp-tfstate` por la API S3). En **Resource Manager** no hace falta: el stack
guarda y bloquea el state. Pasos en [docs/importar-dev.md](docs/importar-dev.md).

PROD fija Terraform `~> 1.5.0` y `oracle/oci ~> 9.15`, y versiona su
`.terraform.lock.hcl` (9.15.0, hashes de linux, macOS y Windows); su
`backend.tf.example` usa la sintaxis de 1.5 (`endpoint`, `force_path_style`). DEV y
global todavía no lo versionan; para generarlo:
`terraform providers lock -platform=linux_amd64 -platform=linux_arm64 -platform=darwin_amd64 -platform=darwin_arm64 -platform=windows_amd64`.

El plan completo de PROD se corre en Resource Manager y se revisa antes de
cualquier apply: [docs/plan-prod-resource-manager.md](docs/plan-prod-resource-manager.md).

## Antes del primer apply

- **Costo de PROD:** ≈ USD 328/mes de lista (dic 2026), 72 % en los 2 nodos
  de PostgreSQL (1 OCPU / 16 GB c/u). Rebasa el presupuesto de 1,600 MXN/mes:
  súbelo antes de crear PROD. DEV no crea base gestionada
  (`enable_database = false`: usa PostgreSQL 17 en la VM).
- **Shapes de PostgreSQL:** el nombre lleva el prefijo
  `PostgreSQL.` (`oci psql shape-summary list-shapes --compartment-id …`);
  sin él, el provider lo lee con prefijo y el plan marca un cambio en cada
  corrida.
- **pg_stat_statements:** se habilita con `oci.admin_enabled_extensions` en
  la configuración; después `CREATE EXTENSION pg_stat_statements;`. Si OCI
  pide además `shared_preload_libraries`, se agrega en
  `extra_config_overrides`.
- **Contraseña de la base:** en PROD la genera Vault (`pg-erp-prod-admin`) y
  no pasa por Terraform; también acepta un secreto existente
  (`db_admin_password_secret_id`). `db_admin_password` en texto queda en el
  state: solo DEV.
- **Base de PostgreSQL, buckets, Vault, llave, secreto e IP del LB:** tienen
  `prevent_destroy`; `terraform destroy` falla a propósito, igual que un plan
  que reemplace la base.
- **Respaldos inmutables:** `erp-prod-backups` lleva una regla de retención
  de 35 días sin bloqueo. Bloquearla es irreversible: va después del cutover
  y de las validaciones, con autorización escrita y dos llaves
  (`backups_retention_lock_time` y `backups_retention_lock_confirm`; si no
  coinciden, el plan falla). Cancelar antes de la fecha es con la CLI, no con
  Terraform: [docs/bloqueo-respaldos-inmutables.md](docs/bloqueo-respaldos-inmutables.md).

## Después del apply

[docs/desplegar-app.md](docs/desplegar-app.md): llaves, `.env`, build y
arranque. Lo que lleva secretos queda fuera de Terraform a propósito.

## Validación

`terraform fmt -check` y `terraform validate` pasan en `envs/global`,
`envs/dev` y `envs/prod` con Terraform 1.5.7 y `oracle/oci` 9.15.0. Sin
credenciales de OCI, el plan se simuló con proveedores falsos
(`terraform test` con `mock_provider`, Terraform 1.9): PROD 82 recursos a
crear, 0 cambios, 0 destrucciones; otra región se rechaza. No se ha corrido
`plan` contra la tenancy.

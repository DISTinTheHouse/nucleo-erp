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
│   ├── storage/          bucket privado versionado + usuario de servicio para la API S3
│   └── erp-environment/  compone todo lo anterior = un ambiente
├── envs/
│   ├── global/           una vez por tenancy (región home): usa modules/iam
│   ├── dev/              10.0.0.0/16, PostgreSQL local en la VM (sin base gestionada)
│   └── prod/             10.1.0.0/16, misma topología, más capacidad y retención
└── docs/
    ├── importar-dev.md            adoptar lo creado a mano + Resource Manager
    ├── desplegar-app.md           después del apply: llaves, .env, build y arranque (DEV y PROD)
    ├── levantar-django-dev.md     detalle de Django en DEV (plantilla .env completa)
    ├── levantar-next-dev.md       detalle de Next y Nginx por host
    ├── certificado-https.md       certificado Let's Encrypt (RSA) para el LB y su renovación
    └── almacenamiento-archivos.md dónde viven hoy los archivos y cómo pasar a Object Storage
```

DEV y PROD llaman el **mismo** módulo `erp-environment`; solo cambian CIDR,
tamaños y retenciones en su `main.tf`. Lo que difiere por persona o secreto
(OCIDs, llaves SSH, contraseña) son variables.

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

- Las security lists quedan sin reglas (incluida la por defecto, que OCI crea
  con SSH 22 abierto a internet). Todo el tráfico lo deciden las NSG, y cada
  salto solo acepta a la NSG anterior, no a un CIDR.
- La base no tiene ruta a internet (solo Service Gateway).
- La región es variable (`region`); DEV está en `mx-monterrey-1` (un solo AD).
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

`.terraform.lock.hcl` no se versiona todavía; al fijar versión del provider
genéralo para todas las plataformas:
`terraform providers lock -platform=linux_amd64 -platform=darwin_arm64 -platform=windows_amd64`.

## Antes del primer apply

- **Costo:** el PostgreSQL gestionado (2 OCPU / 32 GB, ~USD 273/mes de lista)
  ya rebasa el presupuesto de 1,600 MXN/mes. DEV no lo crea
  (`enable_database = false`: usa PostgreSQL 17 en la VM); súbelo antes de
  crear PROD.
- **Shapes de PostgreSQL:** confirma que `VM.Standard.E5.Flex` y 2/32 existen
  en tu región (`oci psql shape-summary list-shapes --compartment-id …`).
- **pg_stat_statements:** se habilita con `oci.admin_enabled_extensions` en
  la configuración; después `CREATE EXTENSION pg_stat_statements;`. Si OCI
  pide además `shared_preload_libraries`, se agrega en
  `extra_config_overrides`.
- **Contraseña de la base:** usa un secreto de OCI Vault
  (`db_admin_password_secret_id`). `db_admin_password` en texto queda en el
  state.
- **Bucket:** tiene `prevent_destroy`; `terraform destroy` falla a propósito.

## Después del apply

[docs/desplegar-app.md](docs/desplegar-app.md): llaves, `.env`, build y
arranque. Lo que lleva secretos queda fuera de Terraform a propósito.

## Validación

`terraform validate` pasa en `envs/global`, `envs/dev` y `envs/prod` con el
provider `oracle/oci` 9.15.0. No se ha corrido `plan` contra la tenancy.

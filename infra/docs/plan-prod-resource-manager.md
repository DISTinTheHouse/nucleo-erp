# Plan completo de PROD en Resource Manager (sin aplicar)

**Objetivo:** ver el `terraform plan` completo de PROD y revisarlo antes de
cualquier apply. En este paso **no se crea nada**: solo se corre un job
*Plan*.

**Solo Monterrey** (decisión definitiva del 14 dic 2026): el stack rechaza
cualquier `region` o `home_region` distinta de `mx-monterrey-1` y no crea
nada en otra región.

## 1. Antes del plan (una vez)

| Paso | Para qué | Cómo |
|---|---|---|
| Imagen Ubuntu A1 | `app_image_id`: las 3 VMs con la misma imagen fija | Cloud Shell, comando de abajo |
| Correo de alarmas | `alert_emails` | Cada correo confirma su suscripción al llegar el aviso de OCI |
| Límites de servicio | Que el apply no falle por cuota | *Governance → Limits, Quotas and Usage*: A1 (5 OCPU más para PROD), PostgreSQL (2 nodos), LB flexible, WAF |
| Quién corre el job | Crea el dynamic group en la raíz | Un **administrador de la tenancy** (ERP-Admins no alcanza) |

```bash
# Imagen Canonical Ubuntu 24.04 para A1 (Cloud Shell)
oci compute image list --compartment-id <OCID de LAZZAR-ERP:PROD> \
  --operating-system "Canonical Ubuntu" --operating-system-version "24.04" \
  --shape VM.Standard.A1.Flex --sort-by TIMECREATED --sort-order DESC \
  --limit 1 --query 'data[0].id' --raw-output
```

Con tu OK, fuera de este stack (no lo toca Terraform de PROD):

- **Presupuesto** de LAZZAR-ERP de 1,600 a 8,000 MXN, alertas 50/80/100 %
  real y 100 % pronóstico.
- **ERP-Devs en PROD** (hallazgo 6): en la política raíz, cambiar
  `read all-resources in compartment LAZZAR-ERP:PROD` por:
  ```
  Allow group 'Default'/'ERP-Devs' to inspect all-resources in compartment LAZZAR-ERP:PROD
  Allow group 'Default'/'ERP-Devs' to read metrics in compartment LAZZAR-ERP:PROD
  Allow group 'Default'/'ERP-Devs' to read log-content in compartment LAZZAR-ERP:PROD
  ```
- **Bloqueo de los respaldos inmutables:** no va en este plan. Es
  irreversible: va después del cutover y de validar respaldos y
  restauraciones, solo con autorización escrita.
  Procedimiento: [bloqueo-respaldos-inmutables.md](bloqueo-respaldos-inmutables.md).

## 2. Crear el stack y correr el plan

1. *Developer Services → Resource Manager → Stacks → Create stack*.
2. *Source code control system* → GitHub, repo `nucleo-erp`, rama del PR
   (`claude/project-thread-px41z3`; después del merge, `develop`).
3. *Working directory*: `infra/envs/prod`. Terraform **1.5.x**.
4. Compartment del stack: **LAZZAR-ERP:PROD**.
5. Variables del formulario:

| Variable | Valor |
|---|---|
| `ssh_public_keys` | tu llave pública (una por línea) |
| `bastion_client_cidrs` | `["<IP fija de la oficina>/32"]`, la misma que DEV. Solo `/32`: un rango o `0.0.0.0/0` hace fallar el plan |
| `app_image_id` | salida del comando de arriba |
| `api_hostname` / `web_hostname` | propuesta: `api.portal-lazzar.com` / `erp.portal-lazzar.com` (pendiente de tu OK; no toca DNS) |
| `alert_emails` | correos de alarmas |
| `lb_certificate_ids` | vacío (el certificado se emite después) |
| `db_admin_password_secret_id` | vacío: la contraseña la genera Vault |
| `waf_mode` | `deteccion` |
| `backups_retention_lock_time` | **vacío** (sin bloqueo) |
| `backups_retention_lock_confirm` | **vacío** (segunda llave del bloqueo) |

6. **Plan** (no *Apply*). Al terminar: *Logs → Download* y compártemelo.

## 3. Qué revisar en el plan

| Revisa | Esperado |
|---|---|
| Resumen | `Plan: 82 to add, 0 to change, 0 to destroy` |
| Región | Todo en `mx-monterrey-1`; nada en otra región |
| Fuera de PROD | Solo el dynamic group `dg-erp-prod-app` (raíz: ahí viven los dynamic groups) |
| DEV | Nada con `dev` en el nombre |
| PostgreSQL | `instance_count = 2`, `PostgreSQL.VM.Standard.E5.Flex`, 1 OCPU / 16 GB, `is_regionally_durable = false`, backups y PITR de 35 días |
| VMs | `vm-erp-app-prod-1` en `FAULT-DOMAIN-1`, `-2` en `FAULT-DOMAIN-2`, runner en `FAULT-DOMAIN-3`; `assign_public_ip = false` |
| LB | IP reservada, `is_delete_protection_enabled = true`, 10–100 Mbps, `bs-api` / `bs-web` / `bs-acme`, política `por_host` |
| Secretos | Ninguna contraseña en el plan: `pg-erp-prod-admin` se genera en Vault |
| Respaldos | `erp-prod-backups` con `retention_rules` `respaldos-inmutables` de 35 días, sin `time_rule_locked`; salida `backups_retention_lock_time` = null |
| Avisos | Regla `erp-prod-acciones-destructivas` y suscripción `erp-prod-avisos-oracle` al tópico de alertas |
| Red | NSG db solo desde NSG app; SSH a las VMs solo desde la subred ops; Bastion con `client_cidr_block_allow_list` = solo la IP fija `/32` |

## 4. Lo que el plan no puede comprobar (se valida en el primer apply)

- **Métricas del LB:** la documentación de Oracle escribe
  `unhealthyBackendServers` y `httpResponses5xx`; versiones anteriores las
  escribían con mayúscula. Después del apply, en *Metrics Explorer*, cada
  alarma debe mostrar datos; si no, se corrige el nombre.
- **Configuración de PostgreSQL:** `compatible_shapes` usa el shape con
  prefijo; si OCI lo rechaza, falla antes de crear la base (sin datos).
- **Contraseña generada:** plantilla `DBAAS_DEFAULT_PASSWORD` de Vault; si
  PostgreSQL no la acepta, falla al crear la base y se usa un secreto propio
  (`db_admin_password_secret_id`).
- **Bastion desde la subred ops:** abrir una sesión a cada VM y al runner.
- **Regla de eventos:** en el segundo plan no debe aparecer cambio en
  `condition`; si OCI reescribe el JSON, se ajusta el formato.
- **Avisos de Oracle:** confirmar en *Announcements → Subscriptions* que la
  suscripción apunta al tópico `erp-prod-alertas`.
- **WAF:** las reglas OWASP se agregan después, con sus llaves:
  `oci waf protection-capability list --compartment-id <OCID tenancy> --all`
  → `waf_protection_capabilities`. Los logs del WAF se activan en
  *Logging → Enable service log*.

## 5. Después

El apply se hace por capas y cada una con tu aprobación (Fase 4 del diseño).
Ningún paso cambia DNS, dominios ni servicios oficiales sin tu OK.

## Secretos de la app

Las VMs solo pueden leer secretos de Vault cuyo nombre empieza con
`erp-prod-app-` (p. ej. `erp-prod-app-secret-key`). El secreto del admin de
la base (`pg-erp-prod-admin`) queda fuera de su alcance.

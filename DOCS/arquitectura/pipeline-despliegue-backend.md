# Pipeline de despliegue — backend

Repo `nucleo-erp`. Todo el pipeline vive en un solo archivo: [.github/workflows/vercel.yml](../../.github/workflows/vercel.yml). Contingencia manual en [render.yaml](../../render.yaml) + [build.sh](../../build.sh), no automatizada.

## Diagrama

```mermaid
flowchart TD
    PR["Pull Request a main"] --> CI
    PUSH["Push a main"] --> CI

    subgraph CI["job: ci"]
        C1["checkout + setup Python 3.12"]
        C2["pip install -r requirements.txt"]
        C3["manage.py check"]
        C4["makemigrations --dry-run --check"]
        C1 --> C2 --> C3 --> C4
    end

    CI -->|solo en PR: termina aquí| DONE_PR["✅ status check en el PR"]
    CI -->|solo en push a main| VIG["job: vigente\n¿el commit sigue siendo la cabeza de main?"]
    VIG -->|sí| MIG

    subgraph MIG["job: migrate_production (needs: ci)"]
        M1["Valida SUPABASE_DATABASE_URL:\nrechaza pooler Session (5432)"]
        M2["manage.py migrate --noinput\ncontra Supabase real"]
        M3["manage.py axes_reset\ncontra Supabase real"]
        M1 --> M2 --> M3
    end

    MIG --> DEP

    subgraph DEP["job: deploy_production (needs: migrate_production)"]
        D1["npm i -g vercel@latest"]
        D2["vercel pull --environment=production"]
        D3["vercel deploy --prod"]
        D1 --> D2 --> D3
    end

    DEP --> POST

    subgraph POST["job: post_deploy_production (needs: deploy_production)"]
        P1["manage.py ligar_transferencias_picking
contra Supabase real"]
    end

    WD["workflow_dispatch manual\n(task=fake_migration)"] --> MAINT

    subgraph MAINT["job: maintenance"]
        MA1["Valida pooler (igual que migrate_production)"]
        MA2["migrate app migracion --fake"]
        MA3["migrate --noinput"]
        MA1 --> MA2 --> MA3
    end
```

`concurrency` — push a `main` y mantenimiento comparten el grupo `production` (`cancel-in-progress: false`): si dos push a `main` llegan cerca uno del otro, el segundo **espera en cola**, no cancela al primero. Evita que dos `migrate`/`deploy` corran a la vez contra la misma Supabase. Cada PR usa su propio grupo (`ci-pr-<número>`, un push nuevo cancela el `ci` anterior del mismo PR). Antes los PR compartían `production`, y como GitHub deja un solo run pendiente por grupo, el `ci` de un PR podía reemplazar a un push a `main` que esperaba turno (#1594).

**Un solo camino a producción (#1594).** Producción solo se despliega desde este workflow:

- `vercel.json` trae `"git": {"deploymentEnabled": {"main": false}}`: la integración Git de Vercel ya no despliega `main` (sigue creando previews de las ramas de PR). Antes también desplegaba `main` por su cuenta, sin esperar a `migrate_production`, y el 2026-12-02 un webhook retrasado de un push anterior (`e1073912`) desplegó a producción 38 min después del merge de #1588 y la regresó a código viejo.
- Job `vigente` (después de `ci`, solo en push a `main`): si el commit del run ya no es la cabeza de `main` (un run retrasado), `migrate_production`, `deploy_production` y `post_deploy_production` no corren. Despliega el run del commit más reciente. Si la consulta a la API falla, el job falla (no se salta en silencio).

---

## 1. `ci` — corre en PR y en push a main

| Paso | Qué valida | Contra qué DB |
|---|---|---|
| `manage.py check` | system checks de Django | ninguna (no conecta) |
| `makemigrations --dry-run --check` | que no falten migraciones por generar | ninguna |

**No corre tests.** La suite en SQLite se quitó en `a316b99` y no vuelve. Los cambios se verifican contra producción: lecturas con `GET` y escrituras o migraciones dentro de una transacción con rollback (ver `CLAUDE.md`, sección Pruebas). Nunca `manage.py test`: crearía la BD de test en Supabase.

En un PR, `ci` es el único job que corre — es el gate de revisión. En push a `main`, si `ci` falla, `migrate_production` y `deploy_production` ni siquiera arrancan (`needs: [ci]`).

## 2. `migrate_production` — solo en push a `main`, después de `ci`

Corre **contra Supabase real**, con `USE_REMOTE_DB=true`. Dos pasos:

1. **Valida el pooler**: parsea `SUPABASE_DATABASE_URL` y rechaza explícitamente el *Session pooler* (puerto 5432) — exige el *Transaction pooler* (6543). Es el mismo check que corre en `maintenance`, duplicado (no extraído a una action compartida).
2. `migrate --noinput` seguido de `axes_reset` (limpia bloqueos de fuerza bruta acumulados).

No hay paso de rollback si `migrate` deja el esquema a medias — depende de que las migraciones sean reversibles o de intervención manual vía `maintenance` (`--fake`).

## 3. `deploy_production` — solo si `migrate_production` tuvo éxito

`vercel deploy --prod` con el CLI de Vercel. Las variables de entorno del **runtime** desplegado (`SECRET_KEY`, `DATABASE_URL`, etc.) no las pasa este job — viven configuradas directamente en el proyecto de Vercel (dashboard), no en el workflow.

### Hallazgo: el entrypoint real no es el que documenta `CLAUDE.md`

`CLAUDE.md` dice "Entry is `api/index.py` → `ERP.wsgi.application`". Pero [vercel.json](../../vercel.json) declara `builds` explícito apuntando a `ERP/wsgi.py` directo (no a `api/index.py`), y cuando `vercel.json` trae `builds`, Vercel usa **solo** eso — ignora el auto-detect de la carpeta `/api`. `ERP/wsgi.py` ya expone `app` (alias de `application`) para que `@vercel/python` lo levante directo.

El `git log` de ambos archivos lo confirma: `api/index.py` no tiene commits después de `92c60e0` ("second try with vercel"), mientras `vercel.json` se siguió tocando después (`f697996 Fix Vercel deployment: Restore builds config...`) — el patrón de "zero-config vía `/api`" se abandonó a favor del `builds` explícito, y `api/index.py` quedó de código muerto sin que nadie lo borrara. Verificar contra el dashboard de Vercel antes de borrarlo (por si acaso se usa una función serverless separada para algo puntual), pero como entrypoint principal del sitio no está en la ruta activa.

### `post_deploy_production` — solo si `deploy_production` tuvo éxito

`vercel deploy --prod` espera a que el build nuevo quede listo; hasta entonces sirve el anterior. Ese build anterior no fija `Transferencia.picking` (EC-916), así que este job corre `manage.py ligar_transferencias_picking` contra Supabase para ligar las TR que creó en esa ventana. Es idempotente: solo toca TR con `picking` en null y solo las que no dejan duda (reglas en `wms/services/transferencia_picking_service.py`); en las demás corridas no cambia nada.

## 4. `maintenance` — manual, `workflow_dispatch`

Tareas: `fake_migration` — aplica `manage.py migrate <app> <migracion> --fake` y luego `migrate --noinput`; `auto_repair` — `reparar_drift`; `ligar_transferencias_picking` — el mismo paso que `post_deploy_production`, para correrlo a mano (p. ej. tras un rollback a un build que no fija `Transferencia.picking`). Existe para cuando el estado de Supabase diverge del historial de migraciones (p. ej. alguien migró a mano, o una migración se aplicó parcialmente). Cualquier otro valor de `task` sale con `exit 1` explícito — no falla en silencio.

## 5. Post-deploy: `/healthz/` y `/readyz/`

Dos endpoints, sin auth, pensados para monitoreo externo (uptime checks) — ninguno lo llama el pipeline automáticamente, no son gate del workflow.

- `GET /healthz/` ([nucleo/api/api_views.py](../../nucleo/api/api_views.py)) — liveness. Responde `{"ok": true}` sin tocar nada externo. Confirma solo que el proceso WSGI levantó.
- `GET /readyz/` ([nucleo/api/api_views.py](../../nucleo/api/api_views.py)) — readiness. Ejecuta `SELECT 1` contra la DB configurada; `200 {"ok": true, "checks": {"database": {"ok": true, "latency_ms": ...}}}` si responde, `503 {"ok": false, ...}` si no. Es el que detecta un Supabase caído o inalcanzable — apunta el monitor de disponibilidad aquí, no a `/healthz/`.

## 6. Contingencia: Render

`render.yaml` + `build.sh`. Mismo código, **comportamiento de migración distinto**: `build.sh` corre `collectstatic` + `migrate` en cada build, a diferencia de Vercel donde migrar es un job de GitHub Actions separado del deploy. Si Render se activa como primario sin ajustar esto, las migraciones pasan a aplicarse en cada build en vez de coordinarse por el workflow — vale la pena tenerlo presente antes de un failover, no asumir que el comportamiento es idéntico solo porque el código es el mismo.

---

## Resumen de hallazgos

| Hallazgo | Severidad |
|---|---|
| `api/index.py` es código muerto — el entrypoint real es `ERP/wsgi.py` vía `vercel.json`, y `CLAUDE.md` documenta el que ya no aplica | baja, pero confunde a quien lea la doc |
| ~~`/healthz/` no valida conexión a DB~~ | resuelto — `/readyz/` cubre esto, `/healthz/` se deja como liveness puro a propósito |
| Sin paso de rollback automatizado tras un deploy o migración fallida | media |
| Validación del pooler duplicada entre `migrate_production` y `maintenance` | baja, cosmético |
| Render (contingencia) migra en build-time, Vercel migra en un job aparte — comportamiento distinto bajo el mismo código | media si se activa Render sin ajustar expectativas |

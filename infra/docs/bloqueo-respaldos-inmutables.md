# Bloqueo de los respaldos inmutables (`erp-prod-backups`)

Procedimiento para bloquear para siempre la regla de inmutabilidad de los
dumps de PROD. **Irreversible.** No se ejecuta sin la autorización escrita del
responsable de PROD, con la fecha exacta.

## 1. Estado y decisión

- **Hoy:** regla `respaldos-inmutables` de **35 días, sin bloqueo**. Nadie
  puede borrar ni sobrescribir un dump de menos de 35 días, pero un
  administrador todavía puede quitar la regla.
- **Decisión (14 dic 2026):** bloquear la regla de 35 días **después del
  cutover** y de comprobar que los respaldos y las restauraciones funcionan
  (sección 4). El primer apply va sin bloqueo.
- **En Terraform:** dos llaves, `backups_retention_lock_time` y
  `backups_retention_lock_confirm`. Vacías = sin bloqueo. Si no coinciden, el
  plan falla. Con una sola llena, también.

## 2. Qué cambia al bloquear

| | Sin bloqueo (hoy) | Bloqueada |
|---|---|---|
| Borrar o sobrescribir un dump de menos de 35 días | Nadie | Nadie |
| Quitar o acortar la regla | Un administrador con `RETENTION_RULE_MANAGE` | Nadie, ni un administrador ni Oracle |
| Alargar la regla | Sí | Sí: es lo único que se puede cambiar |
| Credenciales de administrador robadas | Pueden quitar la regla y luego borrar los dumps | No pueden borrar ningún dump de menos de 35 días |
| Borrar el bucket | Quitando la regla y vaciándolo | Solo vacío: cada dump espera sus 35 días |
| Versionado o replicación hacia el bucket | No | No, para siempre |

- OCI espera **14 días** entre la petición y el bloqueo. En ese tiempo la
  fecha se puede quitar (sección 6). Después, ya no.
- La regla se cuenta desde el `Last-Modified` de cada objeto. Las cargas
  multiparte sin terminar no quedan protegidas.
- El ciclo de vida no puede borrar un objeto protegido: los dumps de más de
  35 días se borran solos; los de `mensual/` siguen 12 meses.
- Los de `mensual/` solo están protegidos sus primeros 35 días; después, un
  administrador sí puede borrarlos. Por eso sigue pendiente la copia mensual
  cifrada fuera de OCI.

## 3. Mientras no esté bloqueada

- **Riesgo:** un administrador, o alguien con sus credenciales, puede quitar
  la regla y después borrar los dumps.
- **Qué protege mientras tanto:**
  - Los backups del servicio PostgreSQL y el PITR de 35 días, que sobreviven
    al borrado del DB system.
  - El correo de la regla `erp-prod-acciones-destructivas` si se borra un
    bucket o la base, o si se programa el borrado del Vault o de la llave.
  - Audit registra cada llamada a la API.
- **Revisión mensual** (Cloud Shell):
  ```
  oci os retention-rule list --bucket-name erp-prod-backups
  ```
  Esperado: una regla `respaldos-inmutables`, `35` `DAYS`. Si falta o cambió:
  incidente; revisar Audit.

## 4. Validaciones antes de pedir la autorización

Todas en verde y con evidencia (fecha, comando, resultado):

- [ ] **V1. Cutover hecho**, PROD estable y sin incidentes de respaldos.
- [ ] **V2. 35 días de dumps** cada hora, sin huecos (24 por día).
- [ ] **V3. Restaurar un dump** (el último y uno de hace unos 30 días) en una
  base temporal y en PostgreSQL sobre una VM temporal: restaura sin errores y
  cuadran conteos por tabla, secuencias y `django_migrations`.
- [ ] **V4. Restaurar un backup del servicio** en un DB system nuevo; se borra
  al terminar.
- [ ] **V5. PITR** a un minuto exacto en un DB system nuevo; un dato conocido
  está o no está según el minuto.
- [ ] **V6. Inmutabilidad sin bloqueo:** con un usuario administrador, borrar
  y sobrescribir un dump de menos de 35 días. OCI rechaza las dos.
- [ ] **V7. Ciclo de vida:** los dumps de más de 35 días desaparecen solos;
  los de `mensual/` siguen.
- [ ] **V8. Alarma de ausencia de dumps:** detener el job 2 horas y comprobar
  que llega el correo.
- [ ] **V9. Costo:** tamaño real del bucket con 35 días de dumps, dentro del
  presupuesto. Bloqueada, la regla ya no se puede acortar para ahorrar.
- [ ] **V10. Privacidad:** aceptado por escrito que los dumps, con datos
  personales, no se pueden borrar antes de 35 días, ni por una solicitud de
  cancelación del titular.
- [ ] **V11. Ensayo en un bucket vacío** (abajo): poner la fecha y quitarla
  con la CLI.

**Ensayo V11.** Bucket vacío, solo para esto. Un bucket vacío se puede borrar
aunque su regla quede bloqueada, así que el ensayo no tiene riesgo. **Nunca
subir objetos a este bucket.**

```
oci os bucket create --compartment-id <OCID LAZZAR-ERP:PROD> --name erp-prod-ensayo-bloqueo
oci os retention-rule create --bucket-name erp-prod-ensayo-bloqueo --display-name ensayo --time-amount 1 --time-unit DAYS
oci os retention-rule list --bucket-name erp-prod-ensayo-bloqueo        # anota el id
oci os retention-rule update --bucket-name erp-prod-ensayo-bloqueo --retention-rule-id <id> \
  --time-amount 1 --time-unit DAYS --time-rule-locked <hoy + 15 días, p. ej. 2027-03-01T18:00:00Z>
oci os retention-rule list --bucket-name erp-prod-ensayo-bloqueo        # muestra time-rule-locked
oci os retention-rule update --bucket-name erp-prod-ensayo-bloqueo --retention-rule-id <id> \
  --time-amount 1 --time-unit DAYS --time-rule-locked ""
oci os retention-rule list --bucket-name erp-prod-ensayo-bloqueo        # sin time-rule-locked
oci os retention-rule delete --bucket-name erp-prod-ensayo-bloqueo --retention-rule-id <id>
oci os bucket delete --bucket-name erp-prod-ensayo-bloqueo
```

- Siempre `--time-amount` y `--time-unit` junto con `--time-rule-locked`: la
  CLI marca error si se da la fecha sin la duración.
- Nunca `--time-amount ""`: eso quita la duración.

## 5. Activar

1. **Autorización escrita** del responsable de PROD con la fecha exacta, al
   menos **15 días** después del día del apply (OCI exige 14). Fechas en UTC:
   `T18:00:00Z` son las 12:00 en CDMX.
2. **Estado actual** (Cloud Shell):
   ```
   oci os retention-rule list --bucket-name erp-prod-backups
   ```
   Esperado: una regla `respaldos-inmutables`, `35` `DAYS`, sin
   `time-rule-locked`. Anotar su `id`.
3. **Resource Manager** → stack de PROD → *Edit* → *Variables*:
   - `backups_retention_lock_time` = la fecha autorizada
   - `backups_retention_lock_confirm` = la misma fecha, escrita otra vez
4. **Plan** (no *Apply*). Revisar:
   - `Plan: 0 to add, 1 to change, 0 to destroy`.
   - Único cambio: `module.erp.module.storage.oci_objectstorage_bucket.backups[0]`,
     con `retention_rules` de `35` `DAYS` y `time_rule_locked` = la fecha.
   - El plan lo muestra como quitar y poner la regla, porque es un conjunto.
     El proveedor hace una sola actualización sobre la misma regla: mismo
     `id`, no la borra (sección 9).
   - Cualquier otro cambio: **no aplicar**. Se corrige por separado y se
     repite el plan.
5. **Apply:** solo con el OK explícito sobre ese plan.
6. **Verificar:**
   ```
   oci os retention-rule list --bucket-name erp-prod-backups
   ```
   Esperado: el mismo `id` del paso 2, `35` `DAYS`, `time-rule-locked` = la
   fecha.
7. **Recordatorios** 7 y 3 días antes de la fecha (lo recomienda Oracle):
   última oportunidad para cancelar.
8. **Después de la fecha:** repetir el paso 6 y la prueba V6.

## 6. Cancelar antes de la fecha

**Quitar la fecha en Terraform no cancela.** El proveedor manda la
actualización sin `timeRuleLocked`, y Oracle indica que la fecha se quita
mandando una cadena vacía. En la prueba (sección 9) el apply dijo *complete*
y la fecha siguió. Por eso se cancela con la CLI:

```
oci os retention-rule update --bucket-name erp-prod-backups --retention-rule-id <id> \
  --time-amount 35 --time-unit DAYS --time-rule-locked ""
oci os retention-rule list --bucket-name erp-prod-backups              # sin time-rule-locked
```

Después, vaciar las dos variables en Resource Manager y correr *Plan*: no
debe haber cambios en `erp-prod-backups`.

## 7. Después del bloqueo

- Las dos variables se quedan con la fecha **para siempre**. Si alguien las
  vacía, el plan propone quitar el bloqueo y el apply falla: OCI no deja
  cambiar una regla bloqueada. No borra nada, pero ningún apply del stack
  pasa hasta restaurarlas.
- `backups_immutable_days` ya no puede bajar de 35 ni quedar en 0.
- Alargar la regla (lo único permitido): con autorización y probado primero
  en el ensayo.
- El bucket solo se borra vacío; en Terraform además tiene `prevent_destroy`.

## 8. Quién puede hacerlo

- Crear, cambiar o quitar la regla: `BUCKET_UPDATE` y
  `RETENTION_RULE_MANAGE`. Bloquearla: además `RETENTION_RULE_LOCK`.
- Hoy los tienen el grupo Administrators de la tenancy y ERP-Admins
  (`manage all-resources` en LAZZAR-ERP). ERP-Devs solo lee PROD.
- Recomendado (requiere aprobación, no va en este cambio): que solo
  Administrators pueda bloquear. Así unas credenciales de ERP-Admins robadas
  tampoco pueden bloquear una regla enorme que infle el costo. Patrón de
  Oracle para administrar buckets sin poder bloquear:
  ```
  Allow group <grupo> to manage buckets in compartment LAZZAR-ERP:PROD
   where request.permission!='RETENTION_RULE_LOCK'
  ```

## 9. Comportamiento comprobado del proveedor

Probado el 14 dic 2026 con `oracle/oci` 9.15.0 y Terraform 1.5.7 contra un
endpoint simulado de Object Storage. Muestra qué llamadas hace el proveedor;
el simulador responde como indica la documentación de Oracle. Lo que hace la
CLI contra OCI real se confirma en el ensayo V11.

| Caso | Llamada del proveedor | Resultado en el simulador |
|---|---|---|
| Poner la fecha | `PUT …/retentionRules/<id>` con `duration` 35 `DAYS` y `timeRuleLocked` | Misma regla, mismo `id`; no borra ni crea |
| Segundo plan, misma fecha | Ninguna | `No changes`, también con la hora en milisegundos |
| Vaciar las variables antes de la fecha | `PUT` sin `timeRuleLocked` | Apply *complete*, la fecha sigue; cada plan vuelve a proponer el cambio |
| Cancelar con la CLI y vaciar las variables | — | `No changes` |
| Regla bloqueada, variables vacías | `PUT` rechazado | El apply falla; nada cambia |

## 10. Fuentes

- Reglas de retención: <https://docs.oracle.com/en-us/iaas/Content/Object/Tasks/usingretentionrules.htm>
- CLI `oci os retention-rule update`: <https://docs.oracle.com/en-us/iaas/tools/oci-cli/latest/oci_cli_docs/cmdref/os/retention-rule/update.html>
- Terraform `oci_objectstorage_bucket`: <https://docs.oracle.com/en-us/iaas/tools/terraform-provider-oci/latest/docs/r/objectstorage_bucket.html>
- Seguridad de Object Storage: <https://docs.oracle.com/en-us/iaas/Content/Security/Reference/objectstorage_security.htm>

# Adoptar en Terraform lo que se creó a mano

## Global (compartments, grupos, política, presupuesto)

Se **importan**: ya existen, tienen nombres fijos y borrarlos sería disruptivo.

1. `cd infra/envs/global`, copia `terraform.tfvars.example` → `terraform.tfvars`.
   Pon en `policy_name` y `budget_display_name` los nombres que ya tienen en la
   consola (el nombre de una política no se puede cambiar sin recrearla).
2. Copia `imports.tf.example` → `imports.tf` y reemplaza los OCID.
3. `terraform init && terraform plan`. Esperado: *10 to import*, y a lo más
   cambios de descripción, etiquetas o la redacción de las reglas de la
   política. Si propone **destruir** algo, detente y revisa.
4. `terraform apply`, borra `imports.tf`.

## DEV (red y bucket)

**La VCN del asistente no se importa: se recrea.** El asistente crea nombres,
tablas de ruteo y security lists que no coinciden con el módulo (la pública
usa la tabla por defecto, y la security list por defecto abre SSH 22 a todo
internet). Importarla daría un plan lleno de diferencias para una red que hoy
está vacía. Recrearla toma minutos y deja DEV idéntico a lo que será PROD.

1. Antes de crear nada dentro de `vcn-erp-dev` (VM, LB, base), bórrala desde
   la consola (*Networking → VCN → Delete*, que elimina subredes y gateways).
2. **Bucket `erp-dev-files`: se importa** (puede tener objetos). Copia
   `envs/dev/imports.tf.example` → `imports.tf` con tu namespace
   (*Perfil → Tenancy → Object storage namespace*).
3. `terraform plan` en `envs/dev`, revisa, `terraform apply`.

Si ya creaste algo dentro de la VCN, avísame y armamos el import recurso por
recurso.

## Resource Manager

1. *Developer Services → Resource Manager → Configuration source providers*:
   conecta GitHub (token con acceso de lectura a este repo).
2. *Stacks → Create stack → Source code control system*, rama `main`,
   **working directory** `infra/envs/dev` (o `infra/envs/prod`, o
   `infra/envs/global`), Terraform **1.5.x**, compartment `LAZZAR-ERP:DEV`
   (o `PROD`). Resource Manager llena `tenancy_ocid`, `region` y
   `compartment_ocid`; el resto se captura en el formulario.
3. *Plan* → revisar → *Apply*. Resource Manager guarda y bloquea el state; no
   uses `backend.tf` ahí.
4. Para adoptar recursos existentes en un stack, sube `imports.tf` en una
   rama, apunta el stack a esa rama, aplica y regresa a `main`.

El stack `global` necesita alguien con permisos de administrador de la
tenancy (crea grupos y políticas en la raíz). Los de `dev`/`prod` crean
políticas e identidades del bucket, así que también los aplica ERP-Admins…
y la política de ERP-Admins hoy solo cubre `LAZZAR-ERP`: crear el usuario y
grupo de servicio en la raíz requiere un administrador de la tenancy, o
`create_storage_service_user = false` y crearlos a mano.

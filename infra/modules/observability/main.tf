# Alertas por correo, logs del LB y alarmas (PROD).
#
# Los suscriptores reciben un correo de OCI para confirmar la suscripción;
# hasta que la confirman no les llega nada.
#
# Las alarmas de PostgreSQL se filtran solo por compartment: en PROD hay un
# único DB system. Las de VM se filtran por OCID para no contar al runner,
# que usa 100 % de CPU al compilar.

locals {
  name = "erp-${var.env}"

  base_alarms = {
    "lb-backends-caidos" = {
      namespace = "oci_lbaas"
      query     = "unhealthyBackendServers[1m].max() > 0"
      severity  = "CRITICAL"
      pending   = "PT10M"
      body      = "Una VM no pasa el health check del LB desde hace 10 min. El ERP sigue en la otra; revisa erp-api/erp-web/nginx en la VM caída."
    }
    "lb-errores-5xx" = {
      namespace = "oci_lbaas"
      query     = "httpResponses5xx[5m].sum() > ${var.lb_5xx_threshold}"
      severity  = "WARNING"
      pending   = "PT5M"
      body      = "Más de ${var.lb_5xx_threshold} respuestas 5xx en 5 min. Revisa los logs de gunicorn/Next y del LB."
    }
    "pg-cpu" = {
      namespace = "oci_postgresql"
      query     = "CpuUtilization[5m].mean() > ${var.pg_cpu_threshold}"
      severity  = "WARNING"
      pending   = "PT15M"
      body      = "CPU de PostgreSQL arriba de ${var.pg_cpu_threshold} % por 15 min. Revisa pg_stat_statements."
    }
    "pg-memoria" = {
      namespace = "oci_postgresql"
      query     = "MemoryUtilization[5m].mean() > ${var.pg_memory_threshold}"
      severity  = "WARNING"
      pending   = "PT15M"
      body      = "Memoria de PostgreSQL arriba de ${var.pg_memory_threshold} % por 15 min."
    }
    "pg-almacenamiento" = {
      namespace = "oci_postgresql"
      query     = "UsedStorage[30m].max() > ${var.pg_storage_gb_threshold}"
      severity  = "WARNING"
      pending   = "PT30M"
      body      = "La base ocupa más de ${var.pg_storage_gb_threshold} GB. Revisa el crecimiento: el almacenamiento se cobra por GB."
    }
    "pg-conexiones" = {
      namespace = "oci_postgresql"
      query     = "Connections[5m].max() > ${var.pg_connections_threshold}"
      severity  = "WARNING"
      pending   = "PT5M"
      body      = "Más de ${var.pg_connections_threshold} conexiones a PostgreSQL. Posible fuga de conexiones."
    }
    "pg-replica-atrasada" = {
      namespace = "oci_postgresql"
      query     = "ReplicationLag[5m].max() > ${var.pg_replication_lag_mb}"
      severity  = "CRITICAL"
      pending   = "PT10M"
      body      = "La réplica de PostgreSQL va atrasada más de ${var.pg_replication_lag_mb} MB por 10 min: un failover ahora podría tardar más."
    }
  }

  # Llaves por posición (vm1, vm2): los OCID no se conocen en el plan.
  vm_alarms = merge([
    for i, id in var.app_instance_ids : {
      "vm${i + 1}-cpu" = {
        namespace = "oci_computeagent"
        query     = "CpuUtilization[5m]{resourceId = \"${id}\"}.mean() > ${var.vm_cpu_threshold}"
        severity  = "WARNING"
        pending   = "PT15M"
        body      = "CPU de la VM app ${i + 1} arriba de ${var.vm_cpu_threshold} % por 15 min."
      }
      "vm${i + 1}-memoria" = {
        namespace = "oci_computeagent"
        query     = "MemoryUtilization[5m]{resourceId = \"${id}\"}.mean() > ${var.vm_memory_threshold}"
        severity  = "CRITICAL"
        pending   = "PT10M"
        body      = "Memoria de la VM app ${i + 1} arriba de ${var.vm_memory_threshold} % por 10 min: riesgo de que el sistema mate gunicorn o Next."
      }
    }
  ]...)

  alarms = merge(local.base_alarms, local.vm_alarms)
}

# ---------- Notificaciones ----------

resource "oci_ons_notification_topic" "alerts" {
  compartment_id = var.compartment_id
  name           = "${local.name}-alertas"
  description    = "Alarmas del ERP (${var.env})"
  freeform_tags  = var.freeform_tags
}

resource "oci_ons_subscription" "email" {
  for_each = toset(var.alert_emails)

  compartment_id = var.compartment_id
  topic_id       = oci_ons_notification_topic.alerts.id
  protocol       = "EMAIL"
  endpoint       = each.value
  freeform_tags  = var.freeform_tags
}

# ---------- Logs ----------

resource "oci_logging_log_group" "this" {
  compartment_id = var.compartment_id
  display_name   = "lg-${local.name}"
  description    = "Logs del ERP (${var.env})"
  freeform_tags  = var.freeform_tags
}

resource "oci_logging_log" "lb" {
  for_each = toset(["access", "error"])

  display_name       = "lb-${local.name}-${each.key}"
  log_group_id       = oci_logging_log_group.this.id
  log_type           = "SERVICE"
  is_enabled         = true
  retention_duration = var.log_retention_days
  freeform_tags      = var.freeform_tags

  configuration {
    compartment_id = var.compartment_id
    source {
      category    = each.key
      resource    = var.load_balancer_id
      service     = "loadbalancer"
      source_type = "OCISERVICE"
    }
  }
}

# ---------- Alarmas ----------

resource "oci_monitoring_alarm" "this" {
  for_each = local.alarms

  compartment_id        = var.compartment_id
  metric_compartment_id = var.compartment_id
  display_name          = "${local.name}-${each.key}"
  namespace             = each.value.namespace
  query                 = each.value.query
  severity              = each.value.severity
  pending_duration      = each.value.pending
  body                  = each.value.body
  message_format        = "ONS_OPTIMIZED"
  destinations          = [oci_ons_notification_topic.alerts.id]
  is_enabled            = true
  freeform_tags         = var.freeform_tags
}

# ---------- Acciones destructivas ----------
#
# Correo inmediato si alguien borra el DB system, un bucket, o programa el
# borrado del Vault o de una llave. Son acciones que la recuperación dentro
# de Monterrey no siempre puede revertir; el aviso da tiempo de cancelar
# (un Vault o una llave se pueden recuperar durante su periodo de espera).

resource "oci_events_rule" "destructive" {
  count = var.enable_destructive_events ? 1 : 0

  compartment_id = var.compartment_id
  display_name   = "${local.name}-acciones-destructivas"
  description    = "Borrado del DB system o de un bucket, o borrado programado del Vault o de una llave"
  is_enabled     = true
  freeform_tags  = var.freeform_tags

  # Mismo formato que el ejemplo del provider ("data": {} incluido).
  condition = jsonencode({
    eventType = [
      "com.oraclecloud.postgresql.deletedbsystem.begin",
      "com.oraclecloud.objectstorage.deletebucket",
      "com.oraclecloud.keymanagementservice.schedulevaultdeletion.begin",
      "com.oraclecloud.keymanagementservice.schedulekeydeletion.begin",
    ]
    data = {}
  })

  actions {
    action {
      action_type = "ONS"
      is_enabled  = true
      topic_id    = oci_ons_notification_topic.alerts.id
      description = "Correo a los suscriptores de alertas"
    }
  }
}

# ---------- Avisos de Oracle ----------
#
# Incidentes, mantenimientos y cambios que Oracle publica para la tenancy
# (solo Monterrey está suscrita). Con una sola región es la forma de saber
# pronto que el problema es de OCI y no del ERP.

resource "oci_announcements_service_announcement_subscription" "oracle" {
  count = var.enable_oracle_announcements ? 1 : 0

  compartment_id      = var.compartment_id
  display_name        = "${local.name}-avisos-oracle"
  description         = "Avisos de Oracle (incidentes y mantenimientos) al tópico de alertas"
  ons_topic_id        = oci_ons_notification_topic.alerts.id
  preferred_time_zone = var.time_zone
  freeform_tags       = var.freeform_tags
}

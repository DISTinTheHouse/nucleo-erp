output "topic_id" {
  value = oci_ons_notification_topic.alerts.id
}

output "log_group_id" {
  value = oci_logging_log_group.this.id
}

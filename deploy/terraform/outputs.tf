output "namespace" {
  description = "Namespace of the release."
  value       = kubernetes_namespace_v1.reviewloop.metadata[0].name
}

output "webhook_url" {
  description = "Set this as the GitHub App's webhook URL (https only works with a TLS secret or a TLS-terminating load balancer)."
  value       = "https://${var.ingress_host}/webhooks/github"
}

output "dashboard_port_forward" {
  description = "Command to open the dashboard on this machine (it has no public address)."
  value       = "kubectl -n ${kubernetes_namespace_v1.reviewloop.metadata[0].name} port-forward svc/dashboard 3000:3000"
}

output "secret_name" {
  description = "Name of the Kubernetes Secret holding every credential (values are not shown)."
  value       = kubernetes_secret_v1.reviewloop.metadata[0].name
}

output "review_dry_run" {
  description = "Whether reviews are only logged."
  value       = var.review_dry_run
}

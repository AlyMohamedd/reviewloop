locals {
  secret_name = "reviewloop-secrets"

  # Only keys that have a value: the chart marks the optional ones optional, so
  # a missing key means "not set", exactly as an empty variable in Compose.
  secret_data = { for k, v in {
    WEBHOOK_SECRET           = var.webhook_secret
    REDIS_PASSWORD           = var.redis_password
    POSTGRES_PASSWORD        = var.postgres_password
    DASHBOARD_TOKEN          = var.dashboard_token
    SESSION_SECRET           = var.session_secret
    GITHUB_APP_CLIENT_ID     = var.github_app_client_id
    GITHUB_APP_CLIENT_SECRET = var.github_app_client_secret
    GITHUB_TOKEN             = var.github_token
    ANTHROPIC_API_KEY        = var.anthropic_api_key
    GEMINI_API_KEY           = var.gemini_api_key
    "github-app.pem"         = var.github_app_private_key
  } : k => v if v != "" }

  app_enabled = var.github_app_id != "" && var.github_app_private_key != ""
}

resource "kubernetes_namespace_v1" "reviewloop" {
  metadata {
    name = var.namespace
    labels = {
      "app.kubernetes.io/part-of" = "reviewloop"
    }
  }
}

# The only place secrets are created. The chart reads this Secret and creates none.
resource "kubernetes_secret_v1" "reviewloop" {
  metadata {
    name      = local.secret_name
    namespace = kubernetes_namespace_v1.reviewloop.metadata[0].name
    labels = {
      "app.kubernetes.io/part-of" = "reviewloop"
    }
  }
  type = "Opaque"
  data = local.secret_data
}

resource "helm_release" "reviewloop" {
  name      = "reviewloop"
  namespace = kubernetes_namespace_v1.reviewloop.metadata[0].name
  chart     = "${path.module}/${var.chart_path}"

  # Wait until the pods are ready, so a failed install is an error here.
  wait    = true
  timeout = 600

  # Nothing sensitive is passed to Helm: the secrets are in the Secret above.
  values = [yamlencode({
    images = {
      registry = var.image_registry
      tag      = var.image_tag
    }
    imagePullSecrets = var.image_pull_secret == "" ? [] : [{ name = var.image_pull_secret }]
    secrets          = { existingSecret = kubernetes_secret_v1.reviewloop.metadata[0].name }
    reviewDryRun     = var.review_dry_run
    reviewProvider   = var.review_provider
    geminiModel      = var.gemini_model
    worker = {
      githubApp = { enabled = local.app_enabled, appId = var.github_app_id }
    }
    api      = { dashboardAllowedLogins = var.dashboard_allowed_logins }
    redis    = { storageClassName = var.storage_class_name }
    postgres = { storageClassName = var.storage_class_name }
    ingress = {
      enabled       = true
      className     = var.ingress_class_name
      host          = var.ingress_host
      tlsSecretName = var.ingress_tls_secret_name
    }
    networkPolicy = {
      enabled                          = var.network_policy_enabled
      ingressControllerNamespaceLabels = { "kubernetes.io/metadata.name" = var.ingress_controller_namespace }
    }
    autoscaling = {
      enabled     = var.autoscaling_enabled
      maxReplicas = var.autoscaling_max_replicas
    }
    tracing = { otlpEndpoint = var.tracing_otlp_endpoint }
    metrics = {
      scrapeNamespace = var.metrics_scrape_namespace
      serviceMonitor  = { enabled = var.metrics_service_monitor }
    }
  })]
}

# ---- Which cluster -------------------------------------------------------

variable "kubeconfig_path" {
  description = "Path of the kubeconfig file of the target cluster. Null uses the KUBE_CONFIG_PATH variable or ~/.kube/config."
  type        = string
  default     = null
}

variable "kube_context" {
  description = "Context in that kubeconfig. Null uses its current context."
  type        = string
  default     = null
}

# ---- What to install -----------------------------------------------------

variable "namespace" {
  description = "Namespace to create. One ReviewLoop release per namespace."
  type        = string
  default     = "reviewloop"
}

variable "chart_path" {
  description = "Path of the Helm chart, relative to this directory."
  type        = string
  default     = "../helm/reviewloop"
}

variable "image_registry" {
  description = "Registry and path the images are pulled from, e.g. ghcr.io/your-account. The release workflow pushes there."
  type        = string
  default     = "ghcr.io/your-account"
}

variable "image_tag" {
  description = "Tag of the three images. Empty uses the chart's appVersion."
  type        = string
  default     = ""
}

variable "image_pull_secret" {
  description = "Name of an existing image pull Secret in the namespace, for a private registry. Empty: none."
  type        = string
  default     = ""
}

variable "ingress_host" {
  description = "Public host name of the gateway, e.g. reviewloop.example.com. It becomes the webhook URL of the GitHub App."
  type        = string
  default     = "reviewloop.example.com"
}

variable "ingress_class_name" {
  description = "IngressClass of your ingress controller (for example nginx). Empty: the cluster default."
  type        = string
  default     = ""
}

variable "ingress_tls_secret_name" {
  description = "Name of an existing TLS Secret (for example made by cert-manager) for the host. Empty: no TLS section."
  type        = string
  default     = ""
}

variable "ingress_controller_namespace" {
  description = "Namespace of the ingress controller, so the network policy lets it reach the gateway."
  type        = string
  default     = "ingress-nginx"
}

variable "network_policy_enabled" {
  description = "Create the NetworkPolicies. They only act if the cluster's network plugin enforces them."
  type        = bool
  default     = true
}

variable "storage_class_name" {
  description = "StorageClass of the Redis and Postgres volumes. Empty: the cluster default."
  type        = string
  default     = ""
}

variable "metrics_scrape_namespace" {
  description = "The one namespace whose pods may reach the metrics ports (9100, 9101). Empty: none may. kube-prometheus-stack uses \"monitoring\"."
  type        = string
  default     = "monitoring"
}

variable "metrics_service_monitor" {
  description = "Create ServiceMonitor objects for the Prometheus Operator. Needs its CRD in the cluster, so the default is false."
  type        = bool
  default     = false
}

variable "autoscaling_enabled" {
  description = "Scale the worker on queue depth with KEDA (installed separately). Never below one worker."
  type        = bool
  default     = false
}

variable "autoscaling_max_replicas" {
  description = "Most workers KEDA may run."
  type        = number
  default     = 5
  validation {
    condition     = var.autoscaling_max_replicas >= 1
    error_message = "autoscaling_max_replicas must be at least 1."
  }
}

variable "tracing_otlp_endpoint" {
  description = "OTLP/HTTP address of a collector for traces. Empty: tracing off. The chart does not open network egress to it."
  type        = string
  default     = ""
}

# ---- Behaviour -----------------------------------------------------------

variable "review_dry_run" {
  description = "\"true\" logs reviews and posts nothing. Set \"false\" only when you want comments on pull requests."
  type        = string
  default     = "true"

  validation {
    condition     = contains(["true", "false"], var.review_dry_run)
    error_message = "review_dry_run must be the string \"true\" or \"false\"."
  }
}

variable "review_provider" {
  description = "stub, claude or gemini. Empty: chosen by which API key is set; with none, the stub."
  type        = string
  default     = ""

  validation {
    condition     = contains(["", "stub", "claude", "gemini"], var.review_provider)
    error_message = "review_provider must be empty, stub, claude or gemini."
  }
}

variable "gemini_model" {
  description = "Overrides the default Gemini model. Empty: the default."
  type        = string
  default     = ""
}

variable "github_app_id" {
  description = "ID of your GitHub App (a number, not a secret). Empty: the worker uses github_token instead."
  type        = string
  default     = ""
}

variable "dashboard_allowed_logins" {
  description = "GitHub logins that may sign in to the dashboard, comma separated. Empty: nobody."
  type        = string
  default     = ""
}

# ---- Secrets: no defaults, never in a file of this repository ---------------
# Give them with TF_VAR_<name> environment variables or a *.tfvars file kept
# outside the repository. They end up in the Terraform state; see README.md.

variable "webhook_secret" {
  description = "The GitHub App's webhook secret."
  type        = string
  sensitive   = true

  validation {
    condition     = length(var.webhook_secret) >= 16
    error_message = "webhook_secret must be at least 16 characters (for example the output of: openssl rand -hex 32)."
  }
}

variable "redis_password" {
  description = "Password of the in-cluster Redis. No tabs or line breaks."
  type        = string
  sensitive   = true

  validation {
    condition     = length(var.redis_password) >= 16
    error_message = "redis_password must be at least 16 characters."
  }
}

variable "postgres_password" {
  description = "Password of the in-cluster Postgres."
  type        = string
  sensitive   = true

  validation {
    condition     = length(var.postgres_password) >= 16
    error_message = "postgres_password must be at least 16 characters."
  }
}

variable "github_app_private_key" {
  description = "Contents of the GitHub App's .pem file. Empty: not set."
  type        = string
  sensitive   = true
  default     = ""
}

variable "github_app_client_id" {
  description = "OAuth client ID of the GitHub App, for the dashboard login. Empty: login off."
  type        = string
  sensitive   = true
  default     = ""
}

variable "github_app_client_secret" {
  description = "OAuth client secret of the GitHub App, for the dashboard login."
  type        = string
  sensitive   = true
  default     = ""
}

variable "session_secret" {
  description = "Signs dashboard login sessions: 16 or more characters. Empty: login off."
  type        = string
  sensitive   = true
  default     = ""
}

variable "dashboard_token" {
  description = "Bearer token for the API and dashboard. Empty: token access off."
  type        = string
  sensitive   = true
  default     = ""
}

variable "github_token" {
  description = "A GitHub token, used only when github_app_id is empty."
  type        = string
  sensitive   = true
  default     = ""
}

variable "anthropic_api_key" {
  description = "Anthropic API key for REVIEW_PROVIDER=claude."
  type        = string
  sensitive   = true
  default     = ""
}

variable "gemini_api_key" {
  description = "Gemini API key for REVIEW_PROVIDER=gemini. The free tier may use prompts to improve Google products."
  type        = string
  sensitive   = true
  default     = ""
}

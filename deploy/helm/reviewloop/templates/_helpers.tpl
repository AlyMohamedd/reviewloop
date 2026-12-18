{{- define "rl.image" -}}
{{ .Values.images.registry }}/reviewloop-{{ .name }}:{{ .Values.images.tag | default .Chart.AppVersion }}
{{- end }}

{{/* An environment variable read from the existing Secret. Never the whole Secret. */}}
{{- define "rl.secretEnv" -}}
- name: {{ .name }}
  valueFrom:
    secretKeyRef:
      name: {{ .root.Values.secrets.existingSecret }}
      key: {{ .key | default .name }}
      optional: {{ .optional | default false }}
{{- end }}

{{- define "rl.labels" -}}
app.kubernetes.io/name: {{ .name }}
app.kubernetes.io/part-of: reviewloop
app.kubernetes.io/managed-by: {{ .root.Release.Service }}
{{- end }}

{{/* Container security: no root, no escalation, no capabilities. */}}
{{- define "rl.containerSecurity" -}}
allowPrivilegeEscalation: false
capabilities:
  drop: ["ALL"]
seccompProfile:
  type: RuntimeDefault
{{- end }}

{{- define "rl.pullSecrets" -}}
{{- with .Values.imagePullSecrets }}
imagePullSecrets:
{{ toYaml . | indent 2 }}
{{- end }}
{{- end }}

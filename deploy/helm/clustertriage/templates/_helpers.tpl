{{- define "clustertriage.image" -}}{{ .Values.image.repository }}:{{ .Values.image.tag | default .Chart.AppVersion }}{{- end }}
{{- define "clustertriage.labels" -}}
app.kubernetes.io/name: clustertriage
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}
{{- define "clustertriage.pod" -}}
automountServiceAccountToken: false
{{- with .Values.imagePullSecrets }}
imagePullSecrets: {{- toYaml . | nindent 2 }}
{{- end }}
securityContext: {runAsNonRoot: true, runAsUser: 10001, fsGroup: 10001, seccompProfile: {type: RuntimeDefault}}
{{- end }}
{{- define "clustertriage.container" -}}
image: {{ include "clustertriage.image" . }}
imagePullPolicy: {{ .Values.image.pullPolicy }}
securityContext: {allowPrivilegeEscalation: false, readOnlyRootFilesystem: true, capabilities: {drop: [ALL]}}
{{- end }}
{{/* Each component gets only the secrets it needs: (list $ "KEY" ...) */}}
{{- define "clustertriage.secretEnv" -}}
{{- $root := index . 0 }}
{{- range rest . }}
- name: {{ . }}
  valueFrom: {secretKeyRef: {name: {{ $root.Values.existingSecret }}, key: {{ . }}}}
{{- end }}
{{- if $root.Values.otlpEndpoint }}
- {name: OTEL_EXPORTER_OTLP_ENDPOINT, value: {{ $root.Values.otlpEndpoint | quote }}}
{{- end }}
- {name: CLUSTERTRIAGE_CONFIG, value: /etc/clustertriage/app.yaml}
{{- end }}

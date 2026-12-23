{{/* ---------------------------------------------------------------- names and labels */}}
{{- define "agentsearch.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "agentsearch.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default .Chart.Name .Values.nameOverride -}}
{{- if contains $name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/* Path prefix of publicUrl ("/agentsearch"), or "" at the root of the host */}}
{{- define "agentsearch.basePath" -}}
{{- trimSuffix "/" (urlParse .Values.publicUrl).path -}}
{{- end -}}

{{/* "<fullname>-<component>" */}}
{{- define "agentsearch.component" -}}
{{- printf "%s-%s" (include "agentsearch.fullname" .root) .name | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "agentsearch.selectorLabels" -}}
app.kubernetes.io/name: {{ include "agentsearch.name" .root }}
app.kubernetes.io/instance: {{ .root.Release.Name }}
app.kubernetes.io/component: {{ .name }}
{{- end -}}

{{- define "agentsearch.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .root.Chart.Name .root.Chart.Version | replace "+" "_" }}
{{ include "agentsearch.selectorLabels" . }}
app.kubernetes.io/version: {{ .root.Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .root.Release.Service }}
app.kubernetes.io/part-of: agentsearch
{{- end -}}

{{/* pod labels: selector labels + extra pod labels */}}
{{- define "agentsearch.podLabels" -}}
{{ include "agentsearch.labels" . }}
{{- with .root.Values.podLabels }}
{{ toYaml . }}
{{- end }}
{{- end -}}

{{/* ---------------------------------------------------------------- images */}}
{{/* dict "root" $ "img" <{repository, tag, digest}> ; tag defaults to appVersion */}}
{{- define "agentsearch.image" -}}
{{- $repo := .img.repository -}}
{{- $reg := .root.Values.global.imageRegistry -}}
{{- if $reg -}}
{{- $parts := splitList "/" $repo -}}
{{- $first := first $parts -}}
{{- if and (gt (len $parts) 1) (or (contains "." $first) (contains ":" $first) (eq $first "localhost")) -}}
{{- $repo = join "/" (rest $parts) -}}
{{- end -}}
{{- $repo = printf "%s/%s" (trimSuffix "/" $reg) $repo -}}
{{- end -}}
{{- if .img.digest -}}
{{- printf "%s@%s" $repo .img.digest -}}
{{- else -}}
{{- printf "%s:%s" $repo (toString (default .root.Chart.AppVersion .img.tag)) -}}
{{- end -}}
{{- end -}}

{{- define "agentsearch.imagePullSecrets" -}}
{{- with .Values.global.imagePullSecrets }}
imagePullSecrets:
{{ toYaml . }}
{{- end }}
{{- end -}}

{{- define "agentsearch.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}
{{- default (include "agentsearch.fullname" .) .Values.serviceAccount.name -}}
{{- else -}}
{{- default "default" .Values.serviceAccount.name -}}
{{- end -}}
{{- end -}}

{{/* ---------------------------------------------------------------- secrets and endpoints */}}
{{- define "agentsearch.secretName" -}}
{{- default (include "agentsearch.fullname" .) .Values.secrets.existingSecret -}}
{{- end -}}

{{- define "agentsearch.dbHost" -}}
{{- if .Values.database.bundled.enabled -}}
{{- include "agentsearch.component" (dict "root" . "name" "postgres") -}}
{{- else -}}
{{- required "database.external.host is required when database.bundled.enabled is false" .Values.database.external.host -}}
{{- end -}}
{{- end -}}

{{- define "agentsearch.dbPort" -}}
{{- if .Values.database.bundled.enabled -}}5432{{- else -}}{{ .Values.database.external.port }}{{- end -}}
{{- end -}}

{{- define "agentsearch.valkeyUrl" -}}
{{- if .Values.valkey.bundled -}}
{{- printf "redis://%s:6379/0" (include "agentsearch.component" (dict "root" . "name" "valkey")) -}}
{{- else -}}
{{- required "valkey.external.url is required when valkey.bundled is false" .Values.valkey.external.url -}}
{{- end -}}
{{- end -}}

{{- define "agentsearch.opensearchUrl" -}}
{{- if .Values.opensearch.external.url -}}
{{- .Values.opensearch.external.url -}}
{{- else -}}
{{- printf "http://%s:9200" (include "agentsearch.component" (dict "root" . "name" "opensearch")) -}}
{{- end -}}
{{- end -}}

{{- define "agentsearch.opensearchOn" -}}
{{- if or .Values.opensearch.enabled .Values.opensearch.external.url -}}true{{- end -}}
{{- end -}}

{{- define "agentsearch.teiUrl" -}}
{{- printf "http://%s:8080" (include "agentsearch.component" (dict "root" .root "name" .name)) -}}
{{- end -}}

{{/* ---------------------------------------------------------------- backend pod pieces */}}
{{/* env of a backend container. dict "root" $ "component" "api|gateway|worker|projector|migrate" */}}
{{- define "agentsearch.backendEnv" -}}
{{- $v := .root.Values -}}
{{- $sec := include "agentsearch.secretName" .root -}}
- name: AS_GATEWAY_INTERNAL_TOKEN
  valueFrom: {secretKeyRef: {name: {{ $sec | quote }}, key: AS_GATEWAY_INTERNAL_TOKEN}}
{{- if $v.database.external.urlsFromSecret }}
- name: AS_DATABASE_URL
  valueFrom: {secretKeyRef: {name: {{ $sec | quote }}, key: AS_DATABASE_URL}}
- name: AS_SYSTEM_DATABASE_URL
  valueFrom: {secretKeyRef: {name: {{ $sec | quote }}, key: AS_SYSTEM_DATABASE_URL}}
{{- else }}
{{- $host := include "agentsearch.dbHost" .root }}
{{- $port := include "agentsearch.dbPort" .root }}
- name: AS_PG_APP_PASSWORD
  valueFrom: {secretKeyRef: {name: {{ $sec | quote }}, key: AS_PG_APP_PASSWORD}}
- name: AS_PG_SYSTEM_PASSWORD
  valueFrom: {secretKeyRef: {name: {{ $sec | quote }}, key: AS_PG_SYSTEM_PASSWORD}}
- name: AS_DATABASE_URL
  value: {{ printf "postgresql://%s:$(AS_PG_APP_PASSWORD)@%s:%s/%s" $v.database.appUser $host $port $v.database.name | quote }}
- name: AS_SYSTEM_DATABASE_URL
  value: {{ printf "postgresql://%s:$(AS_PG_SYSTEM_PASSWORD)@%s:%s/%s" $v.database.systemUser $host $port $v.database.name | quote }}
{{- end }}
{{- if eq .component "api" }}
- name: AS_ADMIN_TOKEN
  valueFrom: {secretKeyRef: {name: {{ $sec | quote }}, key: AS_ADMIN_TOKEN, optional: true}}
{{- end }}
{{- if has .component (list "api" "worker" "migrate") }}
{{- range $v.kek.credentialKeys }}
- name: {{ . }}
  valueFrom: {secretKeyRef: {name: {{ $sec | quote }}, key: {{ . }}, optional: true}}
{{- end }}
{{- end }}
{{- if has .component (list "api" "worker") }}
{{- range $v.secrets.appKeys }}
- name: {{ . }}
  valueFrom: {secretKeyRef: {name: {{ $sec | quote }}, key: {{ . }}, optional: true}}
{{- end }}
{{- end }}
{{- if eq .component "gateway" }}
{{- range $v.secrets.gatewayKeys }}
- name: {{ . }}
  valueFrom: {secretKeyRef: {name: {{ $sec | quote }}, key: {{ . }}, optional: true}}
{{- end }}
{{- end }}
{{- end -}}

{{- define "agentsearch.backendVolumeMounts" -}}
- {name: tmp, mountPath: /tmp}
{{- if and (hasPrefix "local://" .root.Values.kek.uri) .root.Values.kek.existingSecret }}
- {name: kek, mountPath: /run/secrets/agentsearch, readOnly: true}
{{- end }}
{{- if .root.Values.config.modelsToml }}
- {name: models-config, mountPath: /etc/agentsearch/models.toml, subPath: models.toml, readOnly: true}
{{- end }}
{{- if .root.Values.database.caConfigMap }}
- {name: pg-ca, mountPath: /etc/agentsearch/pg-ca, readOnly: true}
{{- end }}
{{- if and .root.Values.valkey.external.caConfigMap (not .root.Values.valkey.bundled) }}
- {name: valkey-ca, mountPath: /etc/agentsearch/valkey-ca, readOnly: true}
{{- end }}
{{- if and .root.Values.persistence.enabled (has .component (list "api" "worker")) }}
- {name: data, mountPath: /var/lib/agentsearch/objects, subPath: objects}
- {name: data, mountPath: /var/lib/agentsearch/sources, subPath: sources}
{{- end }}
{{- end -}}

{{- define "agentsearch.backendVolumes" -}}
- name: tmp
  emptyDir: {sizeLimit: 1Gi}
{{- if and (hasPrefix "local://" .root.Values.kek.uri) .root.Values.kek.existingSecret }}
- name: kek
  secret:
    secretName: {{ .root.Values.kek.existingSecret | quote }}
    defaultMode: 0440
    items: [{key: {{ .root.Values.kek.key | quote }}, path: kek.json}]
{{- end }}
{{- if .root.Values.config.modelsToml }}
- name: models-config
  configMap: {name: {{ include "agentsearch.component" (dict "root" .root "name" "models") }}}
{{- end }}
{{- if .root.Values.database.caConfigMap }}
- name: pg-ca
  configMap: {name: {{ .root.Values.database.caConfigMap }}}
{{- end }}
{{- if and .root.Values.valkey.external.caConfigMap (not .root.Values.valkey.bundled) }}
- name: valkey-ca
  configMap: {name: {{ .root.Values.valkey.external.caConfigMap }}}
{{- end }}
{{- if and .root.Values.persistence.enabled (has .component (list "api" "worker")) }}
- name: data
  persistentVolumeClaim:
    claimName: {{ default (include "agentsearch.component" (dict "root" .root "name" "data")) .root.Values.persistence.existingClaim }}
{{- end }}
{{- end -}}

{{/* init container: wait until the schema has every migration of this image */}}
{{- define "agentsearch.waitForMigrations" -}}
- name: wait-for-migrations
  image: {{ include "agentsearch.image" (dict "root" .root "img" .root.Values.image.backend) }}
  imagePullPolicy: {{ .root.Values.image.pullPolicy }}
  command: ["python", "-c", {{ .root.Files.Get "files/wait_migrations.py" | toJson }}]
  envFrom: [{configMapRef: {name: {{ include "agentsearch.fullname" .root }}}}]
  env:
    {{- include "agentsearch.backendEnv" (dict "root" .root "component" "migrate") | nindent 4 }}
  securityContext: {{- toYaml .root.Values.containerSecurityContext | nindent 4 }}
  resources: {requests: {cpu: 10m, memory: 64Mi}, limits: {memory: 256Mi}}
  volumeMounts:
    - {name: tmp, mountPath: /tmp}
    {{- if .root.Values.database.caConfigMap }}
    - {name: pg-ca, mountPath: /etc/agentsearch/pg-ca, readOnly: true}
    {{- end }}
{{- end -}}

{{/* common pod spec fields */}}
{{- define "agentsearch.podCommon" -}}
serviceAccountName: {{ include "agentsearch.serviceAccountName" . }}
automountServiceAccountToken: false
{{- include "agentsearch.imagePullSecrets" . }}
{{- with .Values.nodeSelector }}
nodeSelector: {{- toYaml . | nindent 2 }}
{{- end }}
{{- with .Values.tolerations }}
tolerations: {{- toYaml . | nindent 2 }}
{{- end }}
{{- with .Values.affinity }}
affinity: {{- toYaml . | nindent 2 }}
{{- end }}
{{- end -}}

{{/* checksum of config that should roll pods when it changes */}}
{{- define "agentsearch.configChecksum" -}}
checksum/config: {{ include (print .Template.BasePath "/configmap.yaml") . | sha256sum }}
{{- end -}}

{{/* NetworkPolicy peer: pods of this release, optionally one component or with a "true" label */}}
{{- define "agentsearch.np.peer" -}}
podSelector:
  matchLabels:
    app.kubernetes.io/name: {{ include "agentsearch.name" .root }}
    app.kubernetes.io/instance: {{ .root.Release.Name }}
    {{- if .component }}
    app.kubernetes.io/component: {{ .component }}
    {{- end }}
    {{- if .label }}
    {{ .label }}: "true"
    {{- end }}
{{- end -}}

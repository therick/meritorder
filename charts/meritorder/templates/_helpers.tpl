{{- define "meritorder.fullname" -}}
{{- if contains .Chart.Name .Release.Name -}}{{ .Release.Name | trunc 63 | trimSuffix "-" }}{{- else -}}{{ printf "%s-%s" .Release.Name .Chart.Name | trunc 63 | trimSuffix "-" }}{{- end -}}
{{- end -}}

{{- define "meritorder.labels" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{- define "meritorder.selector" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{/* An image, called with (dict "root" $ "suffix" "-gpu" "digest" "sha256:..."). With a digest the kubelet pulls exactly
     that image; the tag stays for people to read. image.digest is the plain image's: a variant has its own. */}}
{{- define "meritorder.image" -}}
{{- $suffix := .suffix | default "" -}}
{{- $digest := .digest | default "" -}}
{{- with .root -}}
{{- if and (not $digest) (not $suffix) }}{{ $digest = .Values.image.digest }}{{ end -}}
{{ .Values.image.repository }}:{{ .Values.image.tag | default .Chart.AppVersion }}{{ $suffix }}{{ with $digest }}@{{ . }}{{ end }}
{{- end -}}
{{- end -}}

{{/* Your own certificate authorities (caBundle), for every pod that makes outbound connections: the volume, the mount, and
     the variables Python, requests and the AWS library read. */}}
{{- define "meritorder.caVolume" -}}
{{- with .Values.caBundle }}
{{- if and .configMap .secret }}{{ fail "set one of caBundle.configMap and caBundle.secret" }}{{ end }}
{{- if .configMap }}
- name: ca-bundle
  configMap:
    name: {{ .configMap }}
{{- else if .secret }}
- name: ca-bundle
  secret:
    secretName: {{ .secret }}
    defaultMode: 0444
{{- end }}
{{- end }}
{{- end -}}

{{- define "meritorder.caMount" -}}
{{- if or .Values.caBundle.configMap .Values.caBundle.secret }}
- name: ca-bundle
  mountPath: /etc/meritorder/ca
  readOnly: true
{{- end }}
{{- end -}}

{{- define "meritorder.caEnv" -}}
{{- if or .Values.caBundle.configMap .Values.caBundle.secret }}
{{- $root := . }}
{{- range $name := list "SSL_CERT_FILE" "REQUESTS_CA_BUNDLE" "AWS_CA_BUNDLE" }}
{{- if not (hasKey $root.Values.env $name) }}
- name: {{ $name }}
  value: /etc/meritorder/ca/{{ $root.Values.caBundle.key }}
{{- end }}
{{- end }}
{{- end }}
{{- end -}}

{{/* Where a pod runs and who may pull its image. Called with (dict "root" $ "own" <the component's values>): a
     component's own nodeSelector, tolerations, affinity or priorityClassName replaces the chart-wide one. */}}
{{- define "meritorder.podPlacement" -}}
{{- $own := .own | default dict -}}
{{- with .root.Values.imagePullSecrets }}
imagePullSecrets: {{- toYaml . | nindent 2 }}
{{- end }}
{{- with ($own.priorityClassName | default .root.Values.priorityClassName) }}
priorityClassName: {{ . }}
{{- end }}
{{- with ($own.nodeSelector | default .root.Values.nodeSelector) }}
nodeSelector: {{- toYaml . | nindent 2 }}
{{- end }}
{{- with ($own.tolerations | default .root.Values.tolerations) }}
tolerations: {{- toYaml . | nindent 2 }}
{{- end }}
{{- with ($own.affinity | default .root.Values.affinity) }}
affinity: {{- toYaml . | nindent 2 }}
{{- end }}
{{- end -}}

{{/* Everything the chart exposes outside the cluster: the Ingress and HTTPRoute, and their extras, as a JSON list of
     {kind, name, host(s), serve, ...}. Checks what they serve, and that /metrics isn't open to whoever can reach them. */}}
{{- define "meritorder.exposures" -}}
{{- $out := list -}}
{{- $full := include "meritorder.fullname" . -}}
{{- $groups := .Files.Get "files/paths.yaml" | fromYaml -}}
{{- $token := .Values.metrics.tokenKey -}}
{{- range $kind := list "ingress" "httpRoute" -}}
{{- $main := index $.Values $kind -}}
{{- if $main.enabled -}}
{{- range $i, $e := prepend ($main.extra | default list) (omit $main "extra") -}}
{{- $name := $full -}}
{{- if $i }}{{ $name = printf "%s-%s" $full (required (printf "each %s.extra entry needs a name" $kind) $e.name) }}{{ end -}}
{{- $serve := $e.serve | default (ternary (list) (list "all") (gt $i 0)) -}}
{{- if not $serve }}{{ fail (printf "%s.extra %s needs serve: which of all, api, signIn, console, scim, metrics" $kind $e.name) }}{{ end -}}
{{- $paths := list -}}
{{- range $g := $serve -}}
{{- if eq $g "all" -}}
{{- $paths = list (dict "path" "/" "type" "Prefix") -}}
{{- else if not (hasKey $groups $g) -}}
{{- fail (printf "%s serve: %q isn't one of all, api, signIn, console, scim, metrics" $kind $g) -}}
{{- else if not (has "all" $serve) -}}
{{- $group := index $groups $g -}}
{{- range $group.prefix }}{{ $paths = append $paths (dict "path" . "type" "Prefix") }}{{ end -}}
{{- range $group.exact }}{{ $paths = append $paths (dict "path" . "type" "Exact") }}{{ end -}}
{{- end -}}
{{- end -}}
{{- if and (or (has "all" $serve) (has "metrics" $serve)) (not $token) (not $.Values.metrics.allowOpen) -}}
{{- fail (printf "%s %s would serve /metrics (spend and team names) to anyone who can reach it. Put MERITORDER_METRICS_TOKEN in the Secret and set metrics.tokenKey=MERITORDER_METRICS_TOKEN, or leave metrics out with %s.serve (for example api, console), or set metrics.allowOpen=true on a private network" $kind $name $kind) -}}
{{- end -}}
{{- $out = append $out (merge (dict "kind" $kind "name" $name "paths" ($paths | uniq)) (omit $e "name" "serve" "enabled")) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{- define "meritorder.secretName" -}}
{{- if .Values.existingSecret -}}{{ .Values.existingSecret }}{{- else -}}{{ include "meritorder.fullname" . }}-env{{- end -}}
{{- end -}}

{{/* "true" when some Secret feeds the environment; fails if more than one source is configured. */}}
{{- define "meritorder.hasSecret" -}}
{{- $n := 0 -}}
{{- if .Values.existingSecret }}{{ $n = add1 $n }}{{ end -}}
{{- if .Values.secretEnv }}{{ $n = add1 $n }}{{ end -}}
{{- if .Values.externalSecret.enabled }}{{ $n = add1 $n }}{{ end -}}
{{- if gt $n 1 }}{{ fail "set only one of externalSecret.enabled, existingSecret, and secretEnv" }}{{ end -}}
{{- if gt $n 0 }}true{{ end -}}
{{- end -}}

{{/* Deployment metadata annotations: let Reloader roll the pods when the Secret changes. */}}
{{- define "meritorder.deploymentAnnotations" -}}
{{- if and .Values.secrets.reloadOnChange (include "meritorder.hasSecret" .) }}
annotations:
  secret.reloader.stakater.com/reload: {{ include "meritorder.secretName" . | quote }}
{{- end }}
{{- end -}}

{{/* Pod template metadata: labels and the checksums that roll pods on chart-managed changes. */}}
{{- define "meritorder.podMeta" -}}
{{- with .Values.podLabels }}
{{ toYaml . }}
{{- end }}
{{- end -}}

{{/* Shared pod spec pieces: env, config mounts, security.
     Called with (dict "root" $ "hook" true|false), plus "serviceAccount" for a pod with its own (the
     controller, when it runs GPUs on this cluster), and "own", the component's values (podPlacement). Hook pods
     (migrations) run before the release's ServiceAccount exists, so they use the namespace default.
     The gateway and the worker call nothing in the cluster, so their pods don't get its API token. Workload identity
     doesn't need that one: each cloud's webhook mounts a token of its own. The controller keeps it (GPUs). */}}
{{- define "meritorder.podCommon" -}}
{{- $hook := .hook -}}
{{- $own := .serviceAccount -}}
{{- $placement := dict "root" .root "own" .own -}}
{{- $token := .clusterToken | default false -}}
{{- $sky := .skypilot -}}
{{- with .root -}}
{{- if $own }}
serviceAccountName: {{ $own }}
{{- else if and .Values.serviceAccount.create (not $hook) }}
serviceAccountName: {{ include "meritorder.fullname" . }}
{{- if not (or $token .Values.serviceAccount.automountToken) }}
automountServiceAccountToken: false
{{- end }}
{{- else }}
automountServiceAccountToken: false
{{- end }}
securityContext: {{- toYaml .Values.podSecurityContext | nindent 2 }}
{{- include "meritorder.podPlacement" $placement }}
volumes:
  - name: tmp
    emptyDir: {}
  {{- include "meritorder.caVolume" . | nindent 2 }}
  {{- with .Values.extraVolumes }}
  {{- toYaml . | nindent 2 }}
  {{- end }}
  {{- if and .Values.secrets.mountAsFiles (include "meritorder.hasSecret" .) }}
  - name: secret-files
    secret:
      secretName: {{ include "meritorder.secretName" . }}
      defaultMode: 0440
  {{- end }}
  {{- if .Values.configFiles }}
  - name: config
    configMap:
      name: {{ include "meritorder.fullname" . }}-config
  {{- end }}
  {{- if $sky }}
  {{- /* SkyPilot's home (~/.sky and the SSH configs it writes), and its cloud credentials. */}}
  - name: skypilot-home
    {{- if $sky.home.existingClaim }}
    persistentVolumeClaim:
      claimName: {{ $sky.home.existingClaim }}
    {{- else if $sky.home.persistence }}
    persistentVolumeClaim:
      claimName: {{ include "meritorder.fullname" . }}-skypilot-home
    {{- else }}
    emptyDir: {}
    {{- end }}
  {{- range $i, $c := $sky.credentials }}
  - name: skypilot-credentials-{{ $i }}
    secret:
      secretName: {{ required "each controller.skypilot.credentials entry needs a secret" $c.secret }}
      defaultMode: 0400
  {{- end }}
  {{- end }}
{{- end -}}
{{- end -}}

{{/* Shared container pieces. Called with the root context, or (dict "root" $ "env" (dict NAME value))
     for environment one component alone gets. */}}
{{- define "meritorder.containerCommon" -}}
{{- $extra := dict -}}
{{- $root := . -}}
{{- $sky := "" -}}
{{- if hasKey . "root" }}{{ $root = .root }}{{ $extra = .env | default dict }}{{ $sky = .skypilot | default "" }}{{ end -}}
{{- with $root -}}
imagePullPolicy: {{ .Values.image.pullPolicy }}
securityContext: {{- toYaml .Values.securityContext | nindent 2 }}
envFrom:
  {{- if include "meritorder.hasSecret" . }}
  - secretRef:
      name: {{ include "meritorder.secretName" . }}
  {{- end }}
env:
  - name: MERITORDER_STATE_DIR
    value: /tmp/meritorder
  {{- if not (hasKey .Values.env "MERITORDER_GATEWAY_URL") }}
  # The worker runs console-started evals through the gateway, by its Service.
  - name: MERITORDER_GATEWAY_URL
    value: {{ printf "http://%s:%v" (include "meritorder.fullname" .) .Values.service.port | quote }}
  {{- end }}
  {{- if .Values.compressor.enabled }}
  {{- /* Model-based compression's service (compressor.yaml). Every component gets these: they all validate the
       config, and a team with compression.model on needs compressor.url (the shipped config reads it from here). */}}
  {{- if not (hasKey .Values.env "MERITORDER_COMPRESSOR_URL") }}
  - name: MERITORDER_COMPRESSOR_URL
    value: {{ printf "http://%s-compressor:%v" (include "meritorder.fullname" .) .Values.compressor.port | quote }}
  {{- end }}
  {{- if not (hasKey .Values.env "MERITORDER_COMPRESSOR_MODEL") }}
  - name: MERITORDER_COMPRESSOR_MODEL
    value: {{ .Values.compressor.model | quote }}
  {{- end }}
  {{- end }}
  {{- if .Values.embedder.enabled }}
  {{- /* The local embedding models' service (embedder.yaml): the shipped config's local-embedder backend. */}}
  {{- if not (hasKey .Values.env "MERITORDER_EMBEDDER") }}
  - name: MERITORDER_EMBEDDER
    value: "true"
  {{- end }}
  {{- if not (hasKey .Values.env "MERITORDER_EMBEDDER_URL") }}
  - name: MERITORDER_EMBEDDER_URL
    value: {{ printf "http://%s-embedder:%v/v1" (include "meritorder.fullname" .) .Values.embedder.port | quote }}
  {{- end }}
  {{- end }}
  {{- with .Values.reporting.clickhouse }}
  {{- if .url }}
  # The ledger's copy in ClickHouse (config: reporting.clickhouse); the password comes from the env Secret.
  - name: MERITORDER_CLICKHOUSE_URL
    value: {{ .url | quote }}
  - name: MERITORDER_CLICKHOUSE_DATABASE
    value: {{ .database | default "meritorder" | quote }}
  {{- with .cluster }}
  - name: MERITORDER_CLICKHOUSE_CLUSTER
    value: {{ . | quote }}
  {{- end }}
  - name: MERITORDER_CLICKHOUSE_USER
    value: {{ .user | default "default" | quote }}
  {{- end }}
  {{- end }}
  {{- range $k, $v := .Values.env }}
  - name: {{ $k }}
    value: {{ $v | quote }}
  {{- end }}
  {{- range $k, $v := $extra }}
  {{- if not (hasKey $root.Values.env $k) }}
  - name: {{ $k }}
    value: {{ $v | quote }}
  {{- end }}
  {{- end }}
  {{- if and .Values.metrics.tokenKey (not (hasKey .Values.env "MERITORDER_METRICS_TOKEN")) }}
  {{- if not (include "meritorder.hasSecret" .) }}{{ fail "metrics.tokenKey names a key of the env Secret: set externalSecret, existingSecret or secretEnv" }}{{ end }}
  # /metrics asks for this token. The pod doesn't start if the Secret lacks the key, rather than serve it open.
  - name: MERITORDER_METRICS_TOKEN
    valueFrom:
      secretKeyRef: {name: {{ include "meritorder.secretName" . }}, key: {{ .Values.metrics.tokenKey }}}
  {{- end }}
  {{- include "meritorder.caEnv" . | nindent 2 }}
  {{- with .Values.extraEnv }}
  {{- toYaml . | nindent 2 }}
  {{- end }}
volumeMounts:
  - name: tmp
    mountPath: /tmp
  {{- include "meritorder.caMount" . | nindent 2 }}
  {{- with .Values.extraVolumeMounts }}
  {{- toYaml . | nindent 2 }}
  {{- end }}
  {{- if and .Values.secrets.mountAsFiles (include "meritorder.hasSecret" .) }}
  - name: secret-files
    mountPath: {{ .Values.secrets.mountPath }}
    readOnly: true
  {{- end }}
  {{- range $name, $_ := .Values.configFiles }}
  - name: config
    mountPath: /app/config/{{ $name }}
    subPath: {{ $name }}
  {{- end }}
  {{- if $sky }}
  - name: skypilot-home
    mountPath: /home/meritorder
  {{- range $i, $c := $sky.credentials }}
  - name: skypilot-credentials-{{ $i }}
    mountPath: /home/meritorder/{{ required "each controller.skypilot.credentials entry needs a path" $c.path | trimPrefix "/" }}
    readOnly: true
  {{- end }}
  {{- end }}
{{- end -}}
{{- end -}}

{{/* The controller's own ServiceAccount, when it runs GPUs on this cluster. */}}
{{- define "meritorder.controllerServiceAccount" -}}
{{ include "meritorder.fullname" . }}-controller
{{- end -}}

{{/* Namespaces GPU deployments run in, as a JSON list: controller.kubernetes.namespaces, else the release's. */}}
{{- define "meritorder.gpuNamespaces" -}}
{{- toJson (.Values.controller.kubernetes.namespaces | default (list .Release.Namespace)) -}}
{{- end -}}

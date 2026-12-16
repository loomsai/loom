{{- define "loom-source-worker.name" -}}
{{- if not (regexMatch "^[a-z0-9]([-a-z0-9]*[a-z0-9])?$" .Release.Name) -}}
{{- fail "source worker release name must be a DNS label" -}}
{{- end -}}
{{- printf "sw-%s" .Release.Name -}}
{{- end -}}

{{- define "loom-source-worker.selector" -}}
app.kubernetes.io/name: loom-source-worker
app.kubernetes.io/instance: {{ .Release.Name | quote }}
{{- end -}}

{{- define "loom-source-worker.containerSecurity" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities:
  drop: [ALL]
{{- end -}}

{{- define "loom-source-worker.podPeer" -}}
{{- /* An empty selector would admit every Pod in the namespace. */}}
{{- if not .matchLabels }}
{{- fail "source worker peer needs nonempty matchLabels" }}
{{- end }}
namespaceSelector:
  matchLabels:
    kubernetes.io/metadata.name: {{ .namespace | quote }}
podSelector:
  matchLabels:
    {{- range $label, $value := .matchLabels }}
    {{ $label | quote }}: {{ $value | quote }}
    {{- end }}
{{- end -}}

{{- define "loom-source-worker.syncSelector" -}}
app.kubernetes.io/name: loom-source-sync
app.kubernetes.io/instance: {{ .Release.Name | quote }}
{{- end -}}

{{/* The egress rules of a network object: its DNS servers and its HTTPS destinations. */}}
{{- define "loom-source-worker.egress" -}}
- to:
    {{- range .dns.nameservers }}
    - ipBlock:
        cidr: {{ printf "%s/32" (include "loom-source-worker.ipv4Address" .) | quote }}
    {{- end }}
    {{- range .dns.pods }}
    - {{ include "loom-source-worker.podPeer" . | nindent 6 | trim }}
    {{- end }}
  ports:
    - port: 53
      protocol: UDP
    - port: 53
      protocol: TCP
{{- range .httpsPods }}
- to:
    - {{ include "loom-source-worker.podPeer" . | nindent 6 | trim }}
  ports:
    - port: {{ required "source worker HTTPS egress needs a port" .port }}
      protocol: TCP
{{- end }}
{{- range .httpsCidrs }}
- to:
    - ipBlock:
        cidr: {{ include "loom-source-worker.ipv4Network" .cidr | quote }}
  ports:
    - port: {{ required "source worker HTTPS egress needs a port" .port }}
      protocol: TCP
{{- end }}
{{- end -}}

{{- define "loom-source-worker.ipv4Network" -}}
{{- $parts := splitList "/" . -}}
{{- if or (ne (len $parts) 2) (not (regexMatch "^([1-9]|[12][0-9]|3[0-2])$" (index $parts 1))) -}}
{{- fail "source worker HTTPS egress CIDR must be an IPv4 network with a 1-32 prefix" -}}
{{- end -}}
{{- $_ := include "loom-source-worker.ipv4Address" (index $parts 0) -}}
{{- $address := 0 -}}
{{- range (splitList "." (index $parts 0)) -}}
{{- $address = add (mul $address 256) (int .) -}}
{{- end -}}
{{- $hostBlock := 1 -}}
{{- range (until (int (sub 32 (int (index $parts 1))))) -}}
{{- $hostBlock = mul $hostBlock 2 -}}
{{- end -}}
{{- if ne (mod $address $hostBlock) 0 -}}
{{- fail "source worker HTTPS egress CIDR has host bits set" -}}
{{- end -}}
{{- . -}}
{{- end -}}

{{/* An IPv4 address, refused here as well as in the schema so a Helm that skips the
schema's ipv4 format still cannot render an IPv6 DNS egress rule. */}}
{{- define "loom-source-worker.ipv4Address" -}}
{{- if not (regexMatch "^((25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])\\.){3}(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])$" .) -}}
{{- fail "source worker DNS nameserver or egress CIDR must be an IPv4 address" -}}
{{- end -}}
{{- . -}}
{{- end -}}

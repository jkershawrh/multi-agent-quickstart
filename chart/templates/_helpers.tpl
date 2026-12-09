{{/* Model-serving resource name for one tier (simple|complex).
KServe RawDeployment builds the predictor hostname as
<name>-predictor-<namespace>, and DNS labels are capped at 63
characters. With the default namespace (22 chars) that leaves 30 for
the InferenceService/ServingRuntime name. Cap the name at 30 and
offer model.nameOverride for long release or namespace names.
When simpleModel and complexModel are identical, both tiers collapse
onto one tierless service: running two identical vLLM CPU runtimes
on the same cores thrashes generation (see the README's sequential
CPU validation notes). */}}
{{- define "multi-agent-quickstart.vllmName" -}}
{{- $prefix := .Values.model.nameOverride | default .Release.Name -}}
{{- if eq .Values.model.simpleModel .Values.model.complexModel -}}
{{- trunc 30 (printf "%s-model" $prefix) -}}
{{- else -}}
{{- trunc 30 (printf "%s-%s" $prefix .tier) -}}
{{- end -}}
{{- end -}}

// Package chartcheck checks the rendered Helm chart (deploy/helm/reviewloop)
// against the rules of Milestone 3: each service gets only its own variables,
// as in docker-compose.yml (composecheck.Allowed is the single list); secrets
// only by secretKeyRef; resources, probes and a locked-down security context
// on every container; nothing reachable but the gateway's webhook path.
package chartcheck

import (
	"bytes"
	"errors"
	"fmt"
	"io"
	"slices"
	"sort"
	"strconv"

	"github.com/AlyMohamedd/reviewloop/gateway/internal/composecheck"
	"go.yaml.in/yaml/v3"
)

// Doc is one rendered Kubernetes object.
type Doc = map[string]any

// DashboardSettings is the dashboard's only variable: setting of its proxy,
// no secrets (the dashboard gets none in Compose either).
var DashboardSettings = []string{"API_UPSTREAM"}

// extra are settings a Kubernetes workload has that its Compose service does not.
var extra = map[string][]string{
	"postgres": {"PGDATA"}, // a sub-directory of the volume, which holds lost+found
}

// secretNames are variables whose value must come from a Secret, by name inside
// the container.
var secretNames = []string{"WEBHOOK_SECRET", "REDIS_PASSWORD", "REDISCLI_AUTH", "POSTGRES_PASSWORD",
	"DASHBOARD_TOKEN", "SESSION_SECRET", "GITHUB_APP_CLIENT_SECRET", "GITHUB_APP_CLIENT_ID",
	"GITHUB_TOKEN", "ANTHROPIC_API_KEY", "GEMINI_API_KEY"}

// keyName is the Secret key a variable reads, where it differs from its name.
var keyName = map[string]string{"REDISCLI_AUTH": "REDIS_PASSWORD"}

// Parse splits a rendered multi-document file.
func Parse(data []byte) ([]Doc, error) {
	var docs []Doc
	dec := yaml.NewDecoder(bytes.NewReader(data))
	for {
		var doc Doc
		err := dec.Decode(&doc)
		if errors.Is(err, io.EOF) {
			return docs, nil
		}
		if err != nil {
			return nil, err
		}
		if len(doc) > 0 {
			docs = append(docs, doc)
		}
	}
}

func get(v any, path ...string) any {
	for _, key := range path {
		m, ok := v.(map[string]any)
		if !ok {
			return nil
		}
		v = m[key]
	}
	return v
}

func str(v any) string { s, _ := v.(string); return s }

func list(v any) []any { l, _ := v.([]any); return l }

func name(d Doc) string { return str(get(d, "metadata", "name")) }

// Check returns what is wrong with the rendered chart; nothing means it passes.
// With defaults set, REVIEW_DRY_RUN must be "true" (the chart's default).
func Check(docs []Doc, defaults bool) []string {
	var problems []string
	report := func(format string, args ...any) { problems = append(problems, fmt.Sprintf(format, args...)) }
	seen := map[string]bool{}
	for _, d := range docs {
		kind := str(d["kind"])
		switch kind {
		case "Deployment", "StatefulSet":
			seen[name(d)] = true
			checkWorkload(d, defaults, report)
		case "Service":
			if t := str(get(d, "spec", "type")); t != "" && t != "ClusterIP" {
				report("service %s: type %s, only ClusterIP is allowed", name(d), t)
			}
		case "Secret":
			report("%s %s: the chart must not create Secrets", kind, name(d))
		case "Ingress":
			checkIngress(d, report)
		case "NetworkPolicy", "PersistentVolumeClaim", "ConfigMap", "ServiceMonitor", "ScaledObject", "TriggerAuthentication":
		default:
			report("unexpected kind %s %s", kind, name(d))
		}
	}
	for service := range composecheck.Allowed {
		if !seen[service] && !slices.Contains(composecheck.Optional, service) {
			report("no workload for service %s", service)
		}
	}
	checkMetrics(docs, report)
	checkAutoscaling(docs, report)
	sort.Strings(problems)
	return problems
}

func checkWorkload(d Doc, defaults bool, report func(string, ...any)) {
	svc := name(d)
	allowed, known := composecheck.Allowed[svc]
	if !known {
		report("%s: unknown workload, add it to composecheck.Allowed", svc)
		return
	}
	pod := get(d, "spec", "template", "spec")
	for _, key := range []string{"hostNetwork", "hostPID", "hostIPC"} {
		if get(pod, key) == true {
			report("%s: %s is not allowed", svc, key)
		}
	}
	if get(pod, "securityContext", "runAsNonRoot") != true {
		report("%s: the pod must set runAsNonRoot", svc)
	}
	// Secret volumes: the worker's key file only.
	for _, v := range list(get(pod, "volumes")) {
		if get(v, "secret") != nil && svc != "worker" {
			report("%s: only the worker may mount a Secret", svc)
		}
		if get(v, "hostPath") != nil {
			report("%s: hostPath volumes are not allowed", svc)
		}
	}
	containers := list(get(pod, "containers"))
	if len(containers) != 1 {
		report("%s: expected one container, found %d", svc, len(containers))
	}
	for _, c := range containers {
		cname := str(get(c, "name"))
		if get(c, "envFrom") != nil {
			report("%s: envFrom is not allowed", svc)
		}
		want := map[string]bool{}
		for _, v := range allowed {
			if v == "REDIS_PASSWORD" && svc == "redis" {
				v = "REDISCLI_AUTH"
			}
			want[v] = true
		}
		if svc == "dashboard" {
			for _, v := range DashboardSettings {
				want[v] = true
			}
		}
		for _, v := range extra[svc] {
			want[v] = true
		}
		got := map[string]Doc{}
		for _, e := range list(get(c, "env")) {
			em, _ := e.(map[string]any)
			got[str(em["name"])] = em
		}
		for n, e := range got {
			if !want[n] {
				report("%s: must not receive %s", svc, n)
			}
			ref := get(e, "valueFrom", "secretKeyRef")
			if slices.Contains(secretNames, n) {
				if ref == nil {
					report("%s: %s must come from a Secret (secretKeyRef), not a value", svc, n)
					continue
				}
				if k := str(get(ref, "key")); k != cond(keyName[n] != "", keyName[n], n) {
					report("%s: %s reads Secret key %q", svc, n, k)
				}
			} else if ref != nil {
				report("%s: %s comes from a Secret but is not on the secret list", svc, n)
			}
			if get(e, "valueFrom") != nil && ref == nil {
				report("%s: %s: only secretKeyRef is allowed in valueFrom", svc, n)
			}
		}
		for n := range want {
			if _, ok := got[n]; !ok {
				report("%s: is missing %s", svc, n)
			}
		}
		if defaults && svc == "worker" && str(get(got["REVIEW_DRY_RUN"], "value")) != "true" {
			report("worker: REVIEW_DRY_RUN must default to \"true\"")
		}
		// Resources, probes, security context.
		for _, kind := range []string{"requests", "limits"} {
			for _, res := range []string{"cpu", "memory"} {
				if get(c, "resources", kind, res) == nil {
					report("%s/%s: resources.%s.%s is missing", svc, cname, kind, res)
				}
			}
		}
		for _, probe := range []string{"readinessProbe", "livenessProbe"} {
			if get(c, probe) == nil {
				report("%s/%s: %s is missing", svc, cname, probe)
			}
		}
		if get(c, "securityContext", "allowPrivilegeEscalation") != false {
			report("%s/%s: allowPrivilegeEscalation must be false", svc, cname)
		}
		if !slices.Contains(list(get(c, "securityContext", "capabilities", "drop")), any("ALL")) {
			report("%s/%s: capabilities must drop ALL", svc, cname)
		}
		if get(c, "securityContext", "privileged") == true {
			report("%s/%s: privileged is not allowed", svc, cname)
		}
		for _, p := range list(get(c, "ports")) {
			if get(p, "hostPort") != nil {
				report("%s/%s: hostPort is not allowed", svc, cname)
			}
		}
		// The key file: read-only, at the fixed path, worker only.
		for _, m := range list(get(c, "volumeMounts")) {
			if str(get(m, "mountPath")) == composecheck.KeyTarget && (svc != "worker" || get(m, "readOnly") != true) {
				report("%s: the key file is for the worker, read-only", svc)
			}
		}
	}
}

func cond(c bool, a, b string) string {
	if c {
		return a
	}
	return b
}

func checkIngress(d Doc, report func(string, ...any)) {
	for _, r := range list(get(d, "spec", "rules")) {
		for _, p := range list(get(r, "http", "paths")) {
			if str(get(p, "path")) != "/webhooks/github" || str(get(p, "backend", "service", "name")) != "gateway" {
				report("ingress: only the gateway's /webhooks/github may be published, found %s -> %s",
					str(get(p, "path")), str(get(p, "backend", "service", "name")))
			}
		}
	}
}

// metricsPorts are the metrics ports of the services that have them (M4-02, M4-03).
var metricsPorts = map[string]int{"gateway": 9100, "worker": 9101}

// checkMetrics: the gateway and worker declare a container port "metrics" with
// the number the program listens on, their Service names it, and every
// ServiceMonitor selects a Service of the release and names one of its ports.
// (That no other port reaches the outside is the Service type and Ingress rules.)
func checkMetrics(docs []Doc, report func(string, ...any)) {
	servicePorts := map[string][]string{}   // service name -> port names
	serviceLabels := map[string]map[string]string{}
	for _, d := range docs {
		switch str(d["kind"]) {
		case "Deployment":
			want, ok := metricsPorts[name(d)]
			if !ok {
				continue
			}
			found := false
			for _, c := range list(get(d, "spec", "template", "spec", "containers")) {
				for _, p := range list(get(c, "ports")) {
					if str(get(p, "name")) == "metrics" {
						found = true
						if got, _ := get(p, "containerPort").(int); got != want {
							report("%s: metrics containerPort is %v, the program listens on %d", name(d), get(p, "containerPort"), want)
						}
					}
				}
			}
			if !found {
				report("%s: no container port named metrics", name(d))
			}
		case "Service":
			labels := labelMap(get(d, "metadata", "labels"))
			serviceLabels[name(d)] = labels
			for _, p := range list(get(d, "spec", "ports")) {
				servicePorts[name(d)] = append(servicePorts[name(d)], str(get(p, "name")))
			}
		}
	}
	for service := range metricsPorts {
		if !slices.Contains(servicePorts[service], "metrics") {
			report("service %s: no port named metrics", service)
		}
	}
	for _, d := range docs {
		if str(d["kind"]) != "ServiceMonitor" {
			continue
		}
		selector := labelMap(get(d, "spec", "selector", "matchLabels"))
		if len(selector) == 0 {
			report("ServiceMonitor %s: selector is empty, it would select every service", name(d))
			continue
		}
		var matched []string
		for service, labels := range serviceLabels {
			if hasLabels(labels, selector) {
				matched = append(matched, service)
			}
		}
		if len(matched) != 1 {
			report("ServiceMonitor %s: selector matches %d services of the release, want exactly 1", name(d), len(matched))
			continue
		}
		if len(list(get(d, "spec", "endpoints"))) == 0 {
			report("ServiceMonitor %s: no endpoints", name(d))
		}
		for _, e := range list(get(d, "spec", "endpoints")) {
			if port := str(get(e, "port")); !slices.Contains(servicePorts[matched[0]], port) {
				report("ServiceMonitor %s: port %q is not a port of service %s", name(d), port, matched[0])
			}
		}
	}
}

// The worker's job deadline in seconds (the spec's 40 s) and the stream and group
// the worker reads: a pod must get longer than a job to finish on shutdown, and the
// autoscaler must watch the queue the worker really uses.
const (
	jobDeadlineSeconds = 40
	queueStream        = "reviews:jobs"
	queueGroup         = "reviewers"
)

// checkAutoscaling (M4-07): a worker pod may finish its job before it is killed; and if
// the chart renders a KEDA ScaledObject, it targets the worker, never goes to zero,
// watches the worker's stream and group, leaves the replica count to KEDA, and reads
// Redis with the password of the Secret the worker uses.
func checkAutoscaling(docs []Doc, report func(string, ...any)) {
	var worker Doc
	for _, d := range docs {
		if str(d["kind"]) == "Deployment" && name(d) == "worker" {
			worker = d
		}
	}
	if worker == nil {
		return
	}
	if grace, _ := get(worker, "spec", "template", "spec", "terminationGracePeriodSeconds").(int); grace <= jobDeadlineSeconds {
		report("worker: terminationGracePeriodSeconds is %v, it must exceed the %d s job deadline so a job in flight can finish", get(worker, "spec", "template", "spec", "terminationGracePeriodSeconds"), jobDeadlineSeconds)
	}
	var scaled []Doc
	auth := map[string]Doc{}
	for _, d := range docs {
		switch str(d["kind"]) {
		case "ScaledObject":
			scaled = append(scaled, d)
		case "TriggerAuthentication":
			auth[name(d)] = d
		}
	}
	if len(scaled) == 0 {
		if len(auth) > 0 {
			report("a TriggerAuthentication without a ScaledObject")
		}
		return
	}
	if len(scaled) != 1 {
		report("%d ScaledObjects, want 1", len(scaled))
		return
	}
	so := scaled[0]
	if str(get(so, "spec", "scaleTargetRef", "name")) != "worker" {
		report("ScaledObject %s: it must scale the worker, not %q", name(so), str(get(so, "spec", "scaleTargetRef", "name")))
	}
	if get(worker, "spec", "replicas") != nil {
		report("worker: replicas is set while a ScaledObject owns the count")
	}
	min, minOK := get(so, "spec", "minReplicaCount").(int)
	max, maxOK := get(so, "spec", "maxReplicaCount").(int)
	if !minOK || min < 1 {
		report("ScaledObject %s: minReplicaCount must be set and at least 1 (no scale to zero)", name(so))
	}
	if !maxOK || max < min {
		report("ScaledObject %s: maxReplicaCount must be set and not below the minimum", name(so))
	}
	triggers := list(get(so, "spec", "triggers"))
	if len(triggers) != 1 {
		report("ScaledObject %s: %d triggers, want 1", name(so), len(triggers))
		return
	}
	trigger := triggers[0]
	if str(get(trigger, "type")) != "redis-streams" {
		report("ScaledObject %s: trigger type %q, want redis-streams", name(so), str(get(trigger, "type")))
	}
	if str(get(trigger, "metadata", "stream")) != queueStream || str(get(trigger, "metadata", "consumerGroup")) != queueGroup {
		report("ScaledObject %s: it watches %q/%q, the worker reads %q/%q", name(so),
			str(get(trigger, "metadata", "stream")), str(get(trigger, "metadata", "consumerGroup")), queueStream, queueGroup)
	}
	if str(get(trigger, "metadata", "address")) != "redis:6379" {
		report("ScaledObject %s: address %q, the worker uses redis:6379", name(so), str(get(trigger, "metadata", "address")))
	}
	if n, err := strconv.Atoi(str(get(trigger, "metadata", "lagCount"))); err != nil || n < 1 {
		report("ScaledObject %s: lagCount must be a positive number", name(so))
	}
	for _, key := range []string{"password", "username"} {
		if str(get(trigger, "metadata", key)) != "" {
			report("ScaledObject %s: a credential written in the object (%s)", name(so), key)
		}
	}
	ref := str(get(trigger, "authenticationRef", "name"))
	ta, ok := auth[ref]
	if !ok {
		report("ScaledObject %s: authenticationRef %q is not rendered", name(so), ref)
		return
	}
	workerSecret := ""
	for _, c := range list(get(worker, "spec", "template", "spec", "containers")) {
		for _, e := range list(get(c, "env")) {
			if str(get(e, "name")) == "REDIS_PASSWORD" {
				workerSecret = str(get(e, "valueFrom", "secretKeyRef", "name"))
			}
		}
	}
	refs := list(get(ta, "spec", "secretTargetRef"))
	if len(refs) != 1 || str(get(refs[0], "parameter")) != "password" || str(get(refs[0], "key")) != "REDIS_PASSWORD" ||
		str(get(refs[0], "name")) != workerSecret || workerSecret == "" {
		report("TriggerAuthentication %s: it must read the password from key REDIS_PASSWORD of the worker's Secret %q", name(ta), workerSecret)
	}
}

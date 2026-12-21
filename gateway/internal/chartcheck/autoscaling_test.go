package chartcheck

import (
	"strings"
	"testing"

	"go.yaml.in/yaml/v3"
)

// scalingDocs is what the chart renders with autoscaling.enabled
// (templates/scaledobject.yaml): a TriggerAuthentication and a ScaledObject, no
// replicas on the worker, and KEDA's namespace allowed to reach Redis.
func scalingDocs(t *testing.T) []Doc {
	t.Helper()
	var docs []Doc
	data, _ := yaml.Marshal(load(t))
	if err := yaml.Unmarshal(data, &docs); err != nil {
		t.Fatal(err)
	}
	delete(find(docs, "Deployment", "worker")["spec"].(map[string]any), "replicas")
	for _, d := range docs {
		if d["kind"] == "NetworkPolicy" && name(d) == "redis" {
			from := d["spec"].(map[string]any)["ingress"].([]any)[0].(map[string]any)
			from["from"] = append(list(from["from"]), map[string]any{"namespaceSelector": map[string]any{
				"matchLabels": map[string]any{"kubernetes.io/metadata.name": "keda"}}})
		}
	}
	secret := ""
	for _, e := range envOf(container(find(docs, "Deployment", "worker"))) {
		if m := e.(map[string]any); m["name"] == "REDIS_PASSWORD" {
			secret = get(m, "valueFrom", "secretKeyRef", "name").(string)
		}
	}
	return append(docs,
		Doc{"apiVersion": "keda.sh/v1alpha1", "kind": "TriggerAuthentication", "metadata": map[string]any{"name": "worker-redis"},
			"spec": map[string]any{"secretTargetRef": []any{map[string]any{"parameter": "password", "name": secret, "key": "REDIS_PASSWORD"}}}},
		Doc{"apiVersion": "keda.sh/v1alpha1", "kind": "ScaledObject", "metadata": map[string]any{"name": "worker"},
			"spec": map[string]any{
				"scaleTargetRef": map[string]any{"name": "worker"}, "minReplicaCount": 1, "maxReplicaCount": 5,
				"triggers": []any{map[string]any{"type": "redis-streams",
					"metadata":          map[string]any{"address": "redis:6379", "stream": "reviews:jobs", "consumerGroup": "reviewers", "lagCount": "5"},
					"authenticationRef": map[string]any{"name": "worker-redis"}}}}})
}

func scaled(docs []Doc) map[string]any {
	return find(docs, "ScaledObject", "worker")["spec"].(map[string]any)
}
func trigger(docs []Doc) map[string]any  { return scaled(docs)["triggers"].([]any)[0].(map[string]any) }
func metadata(docs []Doc) map[string]any { return trigger(docs)["metadata"].(map[string]any) }

func TestAutoscalingOfTheChartPasses(t *testing.T) {
	docs := scalingDocs(t)
	if p := Check(docs, true); len(p) != 0 {
		t.Fatalf("problems: %v", p)
	}
	if p := CheckPolicies(docs); len(p) != 0 {
		t.Fatalf("policy problems: %v", p)
	}
}

func TestBadAutoscaling(t *testing.T) {
	cases := []struct {
		name   string
		mutate func([]Doc)
		want   string
	}{
		{"scales to zero", func(d []Doc) { scaled(d)["minReplicaCount"] = 0 }, "at least 1"},
		{"no minimum", func(d []Doc) { delete(scaled(d), "minReplicaCount") }, "at least 1"},
		{"maximum below minimum", func(d []Doc) { scaled(d)["maxReplicaCount"] = 0 }, "not below the minimum"},
		{"scales another deployment", func(d []Doc) { scaled(d)["scaleTargetRef"].(map[string]any)["name"] = "gateway" }, "must scale the worker"},
		{"worker keeps its replicas", func(d []Doc) { find(d, "Deployment", "worker")["spec"].(map[string]any)["replicas"] = 1 }, "replicas is set while a ScaledObject owns"},
		{"watches the wrong stream", func(d []Doc) { metadata(d)["stream"] = "other" }, "the worker reads"},
		{"watches the wrong group", func(d []Doc) { metadata(d)["consumerGroup"] = "workers" }, "the worker reads"},
		{"wrong address", func(d []Doc) { metadata(d)["address"] = "elsewhere:6379" }, "the worker uses redis:6379"},
		{"no threshold", func(d []Doc) { metadata(d)["lagCount"] = "0" }, "lagCount must be a positive number"},
		{"password in the object", func(d []Doc) { metadata(d)["password"] = "hunter2" }, "a credential written in the object"},
		{"another trigger type", func(d []Doc) { trigger(d)["type"] = "cpu" }, "want redis-streams"},
		{"authentication missing", func(d []Doc) { trigger(d)["authenticationRef"].(map[string]any)["name"] = "nothing" }, "is not rendered"},
		{"authentication reads another key", func(d []Doc) {
			find(d, "TriggerAuthentication", "worker-redis")["spec"].(map[string]any)["secretTargetRef"].([]any)[0].(map[string]any)["key"] = "GITHUB_TOKEN"
		}, "must read the password from key REDIS_PASSWORD"},
		{"authentication reads another secret", func(d []Doc) {
			find(d, "TriggerAuthentication", "worker-redis")["spec"].(map[string]any)["secretTargetRef"].([]any)[0].(map[string]any)["name"] = "other"
		}, "must read the password from key REDIS_PASSWORD"},
		{"pod killed before a job can finish", func(d []Doc) {
			find(d, "Deployment", "worker")["spec"].(map[string]any)["template"].(map[string]any)["spec"].(map[string]any)["terminationGracePeriodSeconds"] = 30
		}, "must exceed the 40 s job deadline"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			docs := scalingDocs(t)
			tc.mutate(docs)
			if got := strings.Join(Check(docs, true), "\n"); !strings.Contains(got, tc.want) {
				t.Fatalf("expected %q in:\n%s", tc.want, got)
			}
		})
	}
}

func TestTheGracePeriodRuleAlsoHoldsWithoutAutoscaling(t *testing.T) {
	docs := load(t)
	find(docs, "Deployment", "worker")["spec"].(map[string]any)["template"].(map[string]any)["spec"].(map[string]any)["terminationGracePeriodSeconds"] = 40
	if got := strings.Join(Check(docs, true), "\n"); !strings.Contains(got, "must exceed the 40 s job deadline") {
		t.Fatalf("got %s", got)
	}
}

func TestKedaMayReachRedisOnlyWithAutoscaling(t *testing.T) {
	// Without a ScaledObject, KEDA's namespace is as shut out as any other.
	docs := scalingDocs(t)
	var kept []Doc
	for _, d := range docs {
		if d["kind"] != "ScaledObject" && d["kind"] != "TriggerAuthentication" {
			kept = append(kept, d)
		}
	}
	if got := strings.Join(CheckPolicies(kept), "\n"); !strings.Contains(got, "keda>redis:6379/TCP: allowed=true, want false") {
		t.Fatalf("expected KEDA to be refused without a ScaledObject, got: %s", got)
	}
	// With one but without the rule, the autoscaler could not read the queue.
	with := scalingDocs(t)
	for _, d := range with {
		if d["kind"] == "NetworkPolicy" && name(d) == "redis" {
			spec := d["spec"].(map[string]any)["ingress"].([]any)[0].(map[string]any)
			spec["from"] = spec["from"].([]any)[:2]
		}
	}
	if got := strings.Join(CheckPolicies(with), "\n"); !strings.Contains(got, "keda>redis:6379/TCP: allowed=false, want true") {
		t.Fatalf("expected the missing rule to be reported, got: %s", got)
	}
}

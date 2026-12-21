package chartcheck

import (
	"strings"
	"testing"

	"go.yaml.in/yaml/v3"
)

func TestPoliciesOfDefaultChart(t *testing.T) {
	if p := CheckPolicies(load(t)); len(p) != 0 {
		t.Fatalf("problems:\n%s", strings.Join(p, "\n"))
	}
}

func policy(docs []Doc, n string) Doc { return find(docs, "NetworkPolicy", n) }

func TestBadPolicies(t *testing.T) {
	cases := []struct {
		name   string
		mutate func(d *[]Doc)
		want   string
	}{
		{"no policies at all", func(d *[]Doc) {
			var keep []Doc
			for _, x := range *d {
				if x["kind"] != "NetworkPolicy" {
					keep = append(keep, x)
				}
			}
			*d = keep
		}, "no NetworkPolicy"},
		{"no default deny", func(d *[]Doc) {
			policy(*d, "default-deny")["spec"].(map[string]any)["podSelector"] = map[string]any{"matchLabels": map[string]any{"x": "y"}}
		}, "allowed=true"},
		{"dashboard may reach redis", func(d *[]Doc) {
			e := policy(*d, "dashboard")["spec"].(map[string]any)["egress"].([]any)
			policy(*d, "dashboard")["spec"].(map[string]any)["egress"] = append(e, map[string]any{"to": []any{map[string]any{"podSelector": map[string]any{"matchLabels": map[string]any{"app.kubernetes.io/name": "redis"}}}}})
			r := policy(*d, "redis")["spec"].(map[string]any)["ingress"].([]any)[0].(map[string]any)
			r["from"] = append(r["from"].([]any), map[string]any{"podSelector": map[string]any{"matchLabels": map[string]any{"app.kubernetes.io/name": "dashboard"}}})
		}, "dashboard>redis:6379/TCP: allowed=true"},
		{"api may reach redis", func(d *[]Doc) {
			r := policy(*d, "redis")["spec"].(map[string]any)["ingress"].([]any)[0].(map[string]any)
			r["from"] = append(r["from"].([]any), map[string]any{"podSelector": map[string]any{"matchLabels": map[string]any{"app.kubernetes.io/name": "api"}}})
			policy(*d, "api")["spec"].(map[string]any)["egress"] = append(policy(*d, "api")["spec"].(map[string]any)["egress"].([]any),
				map[string]any{"to": []any{map[string]any{"podSelector": map[string]any{}}}})
		}, "api>redis:6379/TCP: allowed=true"},
		{"worker may reach private addresses", func(d *[]Doc) {
			eg := policy(*d, "worker")["spec"].(map[string]any)["egress"].([]any)
			delete(eg[2].(map[string]any)["to"].([]any)[0].(map[string]any)["ipBlock"].(map[string]any), "except")
		}, "worker>10.0.0.5:443: allowed=true"},
		{"gateway open to everyone", func(d *[]Doc) {
			delete(policy(*d, "gateway")["spec"].(map[string]any)["ingress"].([]any)[0].(map[string]any), "from")
			policy(*d, "gateway")["spec"].(map[string]any)["ingress"] = []any{map[string]any{"ports": []any{map[string]any{"port": 8080, "protocol": "TCP"}}}}
		}, "internet>gateway:8080/TCP: allowed=true"},
		{"gateway not reachable by the ingress", func(d *[]Doc) {
			policy(*d, "gateway")["spec"].(map[string]any)["ingress"] = []any{}
		}, "ingress-controller>gateway:8080/TCP: allowed=false"},
		{"gateway metrics open to everyone", func(d *[]Doc) {
			ing := policy(*d, "gateway")["spec"].(map[string]any)["ingress"].([]any)
			ing[1] = map[string]any{"ports": []any{map[string]any{"port": 9100, "protocol": "TCP"}}}
		}, "internet>gateway:9100/TCP: allowed=true"},
		{"worker metrics reachable by the gateway", func(d *[]Doc) {
			ing := policy(*d, "worker")["spec"].(map[string]any)["ingress"].([]any)[0].(map[string]any)
			ing["from"] = append(ing["from"].([]any), map[string]any{"podSelector": map[string]any{"matchLabels": map[string]any{"app.kubernetes.io/name": "gateway"}}})
			eg := policy(*d, "gateway")["spec"].(map[string]any)
			eg["egress"] = append(eg["egress"].([]any), map[string]any{"to": []any{map[string]any{"podSelector": map[string]any{"matchLabels": map[string]any{"app.kubernetes.io/name": "worker"}}}}})
		}, "gateway>worker:9101/TCP: allowed=true"},
		{"monitoring cannot scrape the gateway", func(d *[]Doc) {
			ing := policy(*d, "gateway")["spec"].(map[string]any)["ingress"].([]any)
			policy(*d, "gateway")["spec"].(map[string]any)["ingress"] = ing[:1]
		}, "monitoring>gateway:9100/TCP: allowed=false"},
		{"monitoring may reach redis", func(d *[]Doc) {
			r := policy(*d, "redis")["spec"].(map[string]any)["ingress"].([]any)[0].(map[string]any)
			r["from"] = append(r["from"].([]any), map[string]any{"namespaceSelector": map[string]any{"matchLabels": map[string]any{"kubernetes.io/metadata.name": "monitoring"}}})
		}, "monitoring>redis:6379/TCP: allowed=true"},
		{"no DNS", func(d *[]Doc) { policy(*d, "allow-dns")["spec"].(map[string]any)["egress"] = []any{} }, "DNS over UDP is denied"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var docs []Doc
			data, _ := yaml.Marshal(load(t))
			if err := yaml.Unmarshal(data, &docs); err != nil {
				t.Fatal(err)
			}
			tc.mutate(&docs)
			got := strings.Join(CheckPolicies(docs), "\n")
			if !strings.Contains(got, tc.want) {
				t.Fatalf("expected %q in:\n%s", tc.want, got)
			}
		})
	}
}

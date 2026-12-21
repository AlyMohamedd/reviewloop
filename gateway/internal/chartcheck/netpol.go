package chartcheck

import (
	"fmt"
	"net"
	"sort"
)

// A Peer is one end of a connection in the model: a pod of the release (Pod),
// or something outside it described by namespace labels (NS) or an address (IP).
type Peer struct {
	Pod string
	NS  map[string]string
	IP  string
}

var (
	inNamespace = map[string]string{"kubernetes.io/metadata.name": "reviewloop"}
	// IngressController stands for a pod of the ingress controller's namespace.
	IngressController = Peer{NS: map[string]string{"kubernetes.io/metadata.name": "ingress-nginx"}}
	dnsServer         = Peer{NS: map[string]string{"kubernetes.io/metadata.name": "kube-system"}}
	// Monitoring stands for a pod of the namespace metrics.scrapeNamespace names
	// (default "monitoring"): Prometheus.
	Monitoring = Peer{NS: map[string]string{"kubernetes.io/metadata.name": "monitoring"}}
	// Keda stands for a pod of autoscaling.kedaNamespace (default "keda"): KEDA's operator (M4-07).
	Keda = Peer{NS: map[string]string{"kubernetes.io/metadata.name": "keda"}}
)

func pod(name string) Peer { return Peer{Pod: name, NS: inNamespace} }

func hasLabels(have, want map[string]string) bool {
	for k, v := range want {
		if have[k] != v {
			return false
		}
	}
	return true
}

func labelMap(v any) map[string]string {
	out := map[string]string{}
	if m, ok := v.(map[string]any); ok {
		for k, val := range m {
			out[k] = str(val)
		}
	}
	return out
}

// selects tells whether a pod selector matches a pod of this release.
func podLabels(p Peer) map[string]string {
	if p.Pod == "" {
		return nil
	}
	return map[string]string{"app.kubernetes.io/name": p.Pod}
}

func matchesPeer(rule any, p Peer) bool {
	if block := get(rule, "ipBlock"); block != nil {
		_, cidr, err := net.ParseCIDR(str(get(block, "cidr")))
		ip := net.ParseIP(p.IP)
		if err != nil || ip == nil || !cidr.Contains(ip) {
			return false
		}
		for _, ex := range list(get(block, "except")) {
			if _, c, err := net.ParseCIDR(str(ex)); err == nil && c.Contains(ip) {
				return false
			}
		}
		return true
	}
	ps, ns := get(rule, "podSelector"), get(rule, "namespaceSelector")
	if ps == nil && ns == nil {
		return false
	}
	if p.Pod == "" && ps != nil {
		return false
	}
	if p.Pod == "" && p.NS == nil {
		return false
	}
	if ns != nil && !hasLabels(p.NS, labelMap(get(ns, "matchLabels"))) {
		return false
	}
	if ps != nil {
		if ns == nil && !hasLabels(p.NS, inNamespace) { // a podSelector alone: this namespace
			return false
		}
		return hasLabels(podLabels(p), labelMap(get(ps, "matchLabels")))
	}
	return true
}

func matchesPorts(ports []any, port int, proto string) bool {
	if len(ports) == 0 {
		return true
	}
	for _, p := range ports {
		pr := str(get(p, "protocol"))
		if pr == "" {
			pr = "TCP"
		}
		var n int
		switch v := get(p, "port").(type) {
		case int:
			n = v
		}
		if pr == proto && n == port {
			return true
		}
	}
	return false
}

func podSelected(d Doc, p Peer) bool {
	return hasLabels(podLabels(p), labelMap(get(d, "spec", "podSelector", "matchLabels"))) && p.Pod != ""
}

func policyTypes(d Doc) map[string]bool {
	out := map[string]bool{}
	for _, t := range list(get(d, "spec", "policyTypes")) {
		out[str(t)] = true
	}
	return out
}

// Allowed models Kubernetes' rules: a connection is allowed if every pod it
// involves that is selected by a policy of that direction has a rule for it.
func Allowed(docs []Doc, src, dst Peer, port int, proto string) bool {
	direction := func(self Peer, other Peer, field, peers string) bool {
		if self.Pod == "" {
			return true // outside the release: not governed by these policies
		}
		selected := false
		for _, d := range docs {
			if d["kind"] != "NetworkPolicy" || !policyTypes(d)[field] || !podSelected(d, self) {
				continue
			}
			selected = true
			for _, r := range list(get(d, "spec", lower(field))) {
				if len(list(get(r, peers))) == 0 && matchesPorts(list(get(r, "ports")), port, proto) {
					return true // a rule without peers is open to everyone
				}
				for _, peer := range list(get(r, peers)) {
					if matchesPeer(peer, other) && matchesPorts(list(get(r, "ports")), port, proto) {
						return true
					}
				}
			}
		}
		return !selected
	}
	return direction(src, dst, "Egress", "to") && direction(dst, src, "Ingress", "from")
}

func lower(s string) string {
	if s == "Egress" {
		return "egress"
	}
	return "ingress"
}

type flow struct {
	src, dst Peer
	port     int
	proto    string
	name     string
}

// CheckPolicies returns what is wrong with the NetworkPolicies: every
// connection listed in the plan is allowed, and every other one in the matrix
// is denied.
func CheckPolicies(docs []Doc) []string {
	pods := map[string]struct {
		port  int
		proto string
	}{"gateway": {8080, "TCP"}, "redis": {6379, "TCP"}, "postgres": {5432, "TCP"}, "api": {8081, "TCP"},
		"dashboard": {3000, "TCP"}, "worker": {9, "TCP"}}
	// Metrics ports (M4-06), 9100 on the gateway and 9101 on the worker, are in
	// the allowed list below and in the ports tried: only the monitoring
	// namespace may reach them.
	internet := Peer{IP: "140.82.112.3"}
	sources := map[string]Peer{"ingress-controller": IngressController, "internet": internet, "monitoring": Monitoring, "keda": Keda}
	for name := range pods {
		sources[name] = pod(name)
	}
	allowed := map[string]bool{
		"ingress-controller>gateway:8080/TCP": true,
		"gateway>redis:6379/TCP":              true,
		"worker>redis:6379/TCP":               true,
		"worker>postgres:5432/TCP":            true,
		"api>postgres:5432/TCP":               true,
		"dashboard>api:8081/TCP":              true,
		"monitoring>gateway:9100/TCP":         true,
		"monitoring>worker:9101/TCP":          true,
	}
	var problems []string
	have := false
	for _, d := range docs {
		if d["kind"] == "NetworkPolicy" {
			have = true
		}
		// KEDA's operator reads the queue depth from Redis, and only when a ScaledObject exists.
		if d["kind"] == "ScaledObject" {
			allowed["keda>redis:6379/TCP"] = true
		}
	}
	if !have {
		return []string{"no NetworkPolicy in the chart"}
	}
	var names []string
	for n := range sources {
		names = append(names, n)
	}
	sort.Strings(names)
	// Every pair of sources and pods, on the pod's own port, and on a few others.
	for _, s := range names {
		for dname, dp := range pods {
			for _, port := range []int{dp.port, 22, 80, 443, 6379, 5432, 8080, 8081, 3000, 9100, 9101} {
				key := fmt.Sprintf("%s>%s:%d/TCP", s, dname, port)
				want := allowed[key]
				if s == dname {
					continue // a pod reaching itself is not a policy question
				}
				if got := Allowed(docs, sources[s], pod(dname), port, "TCP"); got != want {
					problems = append(problems, fmt.Sprintf("%s: allowed=%v, want %v", key, got, want))
				}
			}
		}
	}
	// The outside world: HTTPS for the worker and the api only, no private or metadata addresses.
	for _, s := range names {
		if _, ok := pods[s]; !ok {
			continue
		}
		for _, c := range []struct {
			ip   string
			port int
			want bool
		}{{"140.82.112.3", 443, s == "worker" || s == "api"}, {"140.82.112.3", 80, false}, {"10.0.0.5", 443, false},
			{"192.168.1.1", 443, false}, {"169.254.169.254", 80, false}, {"169.254.169.254", 443, false}} {
			if got := Allowed(docs, pod(s), Peer{IP: c.ip}, c.port, "TCP"); got != c.want {
				problems = append(problems, fmt.Sprintf("%s>%s:%d: allowed=%v, want %v", s, c.ip, c.port, got, c.want))
			}
		}
		for _, proto := range []string{"UDP", "TCP"} {
			if !Allowed(docs, pod(s), dnsServer, 53, proto) {
				problems = append(problems, fmt.Sprintf("%s: DNS over %s is denied", s, proto))
			}
		}
		if Allowed(docs, pod(s), dnsServer, 8080, "TCP") {
			problems = append(problems, fmt.Sprintf("%s: more than DNS is open towards kube-system", s))
		}
	}
	return problems
}

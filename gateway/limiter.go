package main

import "sync"

// Limits on the memory held by request bodies.
//
// The webhook body is read into memory before the sender can be
// authenticated, so anyone who can reach the port can make the gateway
// allocate up to maxBodyBytes per request. bodyLimiter caps the total.
const (
	// bodyBudget is the most body memory held at once: five bodies of the
	// maximum size. A real GitHub delivery is usually a few tens of KiB, so
	// this admits thousands of normal webhooks at the same time. Containers
	// need room for this plus Go's own overhead (see the README).
	bodyBudget = 128 << 20

	// smallBody is the largest body that may use the last bodyHeadroom of the
	// budget. Larger bodies are refused once the budget is nearly full, so a
	// flood of big uploads cannot keep normal webhooks out.
	smallBody = 1 << 20

	// bodyHeadroom is kept free for small bodies.
	bodyHeadroom = 8 << 20
)

// bodyLimiter is a weighted, non-blocking semaphore over bytes. A request
// reserves what it may hold before its body is read and releases it when the
// handler returns. It never makes a request wait: a request that does not fit
// is refused, because GitHub does not redeliver and a queue of waiting
// requests would itself hold connections.
type bodyLimiter struct {
	budget, small, headroom int64

	mu   sync.Mutex
	used int64
	max  int64 // highest value used has had
}

func newBodyLimiter(budget, small, headroom int64) *bodyLimiter {
	return &bodyLimiter{budget: budget, small: small, headroom: headroom}
}

// tryAcquire reserves n bytes and reports whether it did. Bodies larger than
// the small size may not use the last headroom bytes of the budget.
func (l *bodyLimiter) tryAcquire(n int64) bool {
	if n < 0 {
		return false
	}
	ceiling := l.budget
	if n > l.small {
		ceiling -= l.headroom
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.used+n > ceiling {
		return false
	}
	l.used += n
	l.max = max(l.max, l.used)
	return true
}

// release gives back n bytes reserved by a successful tryAcquire.
func (l *bodyLimiter) release(n int64) {
	l.mu.Lock()
	l.used -= n
	l.mu.Unlock()
}

// inFlight is the number of bytes reserved now.
func (l *bodyLimiter) inFlight() int64 {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.used
}

// peak is the most bytes that were ever reserved at once.
func (l *bodyLimiter) peak() int64 {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.max
}

package main

import (
	"math/rand"
	"sync"
	"testing"
)

func TestBodyLimiterAdmission(t *testing.T) {
	// budget 100, a body of at most 10 is small, large bodies leave 20 free.
	l := newBodyLimiter(100, 10, 20)

	steps := []struct {
		name   string
		n      int64
		want   bool
		inFlow int64
	}{
		{"large fits", 50, true, 50},
		{"large up to its ceiling (80)", 30, true, 80},
		{"large past its ceiling is refused", 11, false, 80},
		{"small still fits above the large ceiling", 10, true, 90},
		{"small fills the budget", 10, true, 100},
		{"nothing fits when full", 1, false, 100},
		{"empty body is always admitted", 0, true, 100},
	}
	for _, s := range steps {
		if got := l.tryAcquire(s.n); got != s.want {
			t.Fatalf("%s: tryAcquire(%d) = %v, want %v", s.name, s.n, got, s.want)
		}
		if got := l.inFlight(); got != s.inFlow {
			t.Fatalf("%s: inFlight = %d, want %d", s.name, got, s.inFlow)
		}
	}
	if l.peak() != 100 {
		t.Errorf("peak = %d, want 100", l.peak())
	}

	l.release(50)
	if !l.tryAcquire(11) {
		t.Error("capacity was not recovered after release")
	}
}

func TestBodyLimiterRejectsMoreThanTheBudget(t *testing.T) {
	l := newBodyLimiter(100, 10, 20)
	if l.tryAcquire(101) {
		t.Error("a request bigger than the whole budget was admitted")
	}
	if l.inFlight() != 0 {
		t.Errorf("inFlight = %d after a refusal, want 0", l.inFlight())
	}
}

func TestBodyLimiterConcurrentUseStaysWithinBudget(t *testing.T) {
	const budget = 1000
	l := newBodyLimiter(budget, 50, 100)

	var wg sync.WaitGroup
	for g := 0; g < 64; g++ {
		wg.Add(1)
		go func(seed int64) {
			defer wg.Done()
			rng := rand.New(rand.NewSource(seed))
			for i := 0; i < 2000; i++ {
				n := int64(rng.Intn(400))
				if l.tryAcquire(n) {
					if got := l.inFlight(); got > budget {
						t.Errorf("inFlight = %d, over the budget %d", got, budget)
						return
					}
					l.release(n)
				}
			}
		}(int64(g))
	}
	wg.Wait()

	if l.inFlight() != 0 {
		t.Errorf("inFlight = %d after everything was released, want 0", l.inFlight())
	}
	if l.peak() > budget {
		t.Errorf("peak = %d, over the budget %d", l.peak(), budget)
	}
	if l.peak() == 0 {
		t.Error("peak = 0, the test never admitted anything")
	}
}

package loom

import (
	"fmt"
	"math"
	"testing"
	"time"
)

func TestJitteredBackoffNeverExceedsCapOrRejectsFittingBudget(t *testing.T) {
	for _, cap := range []time.Duration{100 * time.Millisecond, time.Duration(math.MaxInt64 - 1)} {
		for _, jitter := range []float64{0, 0.5, 1} {
			t.Run(fmt.Sprintf("%s/jitter=%g", cap, jitter), func(t *testing.T) {
				p := DefaultRetryPolicy()
				p.MaxAttempts = 100
				p.Backoff, p.BackoffMax, p.BackoffJitter = cap, cap, jitter
				p.TotalBackoffBudget = cap
				for sample := 0; sample < 128; sample++ {
					delay, allowed := p.delay(2, 0, nil)
					if delay < 0 || delay > cap || !allowed {
						t.Fatalf("sample=%d delay=%v cap=%v allowed=%v", sample, delay, cap, allowed)
					}
				}
			})
		}
	}
}

func TestBackoffCapIsAppliedBeforeRemainingBudgetCheck(t *testing.T) {
	p := DefaultRetryPolicy()
	p.Backoff, p.BackoffMax, p.BackoffJitter = time.Second, 100*time.Millisecond, 1
	p.TotalBackoffBudget = 150 * time.Millisecond
	for sample := 0; sample < 128; sample++ {
		delay, allowed := p.delay(2, 50*time.Millisecond, nil)
		if !allowed || delay > 100*time.Millisecond {
			t.Fatalf("fitting retry rejected: delay=%v allowed=%v", delay, allowed)
		}
	}
	p.BackoffJitter = 0
	if _, allowed := p.delay(2, 100*time.Millisecond, nil); allowed {
		t.Fatal("retry exceeded the remaining budget")
	}
}

func TestBackoffCapDoesNotReplaceRetryAfterCap(t *testing.T) {
	p := DefaultRetryPolicy()
	p.BackoffMax = 100 * time.Millisecond
	p.MaxRetryAfter = 300 * time.Millisecond
	hint := 200 * time.Millisecond
	if delay, allowed := p.delay(1, 0, &hint); !allowed || delay != hint {
		t.Fatalf("accepted hint changed: delay=%v allowed=%v", delay, allowed)
	}
	p.MaxRetryAfter = 150 * time.Millisecond
	for sample := 0; sample < 128; sample++ {
		if delay, allowed := p.delay(1, 0, &hint); !allowed || delay > p.BackoffMax {
			t.Fatalf("fallback exceeded backoff cap: delay=%v allowed=%v", delay, allowed)
		}
	}
}

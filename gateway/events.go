package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"strings"
	"time"
)

// job is the payload of a "reviews:jobs" stream entry (the spec's job contract).
type job struct {
	DeliveryID string `json:"delivery_id"`
	Repo       string `json:"repo"`
	PRNumber   int    `json:"pr_number"`
	HeadSHA    string `json:"head_sha"`
	Action     string `json:"action"`
	EnqueuedAt string `json:"enqueued_at"`
}

// pullRequestEvent holds the parts of a pull_request payload the gateway reads.
type pullRequestEvent struct {
	Action      string `json:"action"`
	PullRequest struct {
		Number int  `json:"number"`
		Draft  bool `json:"draft"`
		Head   struct {
			SHA string `json:"sha"`
		} `json:"head"`
	} `json:"pull_request"`
	// The base repository, which owns the pull request even when it comes from
	// a fork.
	Repository struct {
		FullName string `json:"full_name"`
	} `json:"repository"`
}

var (
	repoPattern = regexp.MustCompile(`^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$`)
	shaPattern  = regexp.MustCompile(`^[0-9a-fA-F]{40}$`)
)

// mapEvent applies the spec's filters in order (event type, action, draft,
// required fields) to an authenticated webhook. It returns a non-empty ignored
// reason for an event that needs no review, an error for a malformed payload,
// and otherwise the job to queue, stamped with now.
func mapEvent(event, deliveryID string, body []byte, now time.Time) (j job, ignored string, err error) {
	// Other events are not parsed at all.
	if event != "pull_request" {
		return job{}, "not a pull_request event", nil
	}

	var payload pullRequestEvent
	if err := json.Unmarshal(body, &payload); err != nil {
		return job{}, "", fmt.Errorf("malformed JSON payload: %w", err)
	}

	switch payload.Action {
	case "opened", "synchronize", "reopened", "ready_for_review":
	case "":
		return job{}, "", errors.New("missing action")
	default:
		return job{}, "ignored action", nil
	}
	pr := payload.PullRequest
	if pr.Draft {
		return job{}, "draft pull request", nil
	}

	switch {
	case deliveryID == "":
		return job{}, "", errors.New("missing X-GitHub-Delivery header")
	case !validRepo(payload.Repository.FullName):
		return job{}, "", errors.New("missing or invalid repository.full_name")
	case pr.Number <= 0:
		return job{}, "", errors.New("missing or invalid pull_request.number")
	case !shaPattern.MatchString(pr.Head.SHA):
		return job{}, "", errors.New("missing or invalid pull_request.head.sha")
	}

	return job{
		DeliveryID: deliveryID,
		Repo:       payload.Repository.FullName,
		PRNumber:   pr.Number,
		HeadSHA:    pr.Head.SHA,
		Action:     payload.Action,
		EnqueuedAt: now.UTC().Format(time.RFC3339),
	}, "", nil
}

// validRepo reports whether name is "owner/name". The worker builds GitHub API
// paths from it, so dot segments and other characters are refused.
func validRepo(name string) bool {
	if !repoPattern.MatchString(name) {
		return false
	}
	owner, repo, _ := strings.Cut(name, "/")
	return owner != "." && owner != ".." && repo != "." && repo != ".."
}

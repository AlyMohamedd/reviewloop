// Load test for the ReviewLoop gateway (ticket M4-08). Sends signed pull_request
// webhooks to a gateway on THIS machine and nothing else. Run it with
// scripts/loadtest/run.sh, which also checks the result (nothing lost, nothing
// posted twice, the queue drained).
//
// Every request is a different pull request with its own delivery id, and is
// signed with the gateway's WEBHOOK_SECRET exactly as GitHub does it. The stack
// under test must use the stub reviewer in dry run: no GitHub, Gemini or Claude
// call is made, and the fixture's repository is made up.
import crypto from "k6/crypto";
import exec from "k6/execution";
import http from "k6/http";
import { Counter } from "k6/metrics";

// The only hosts this script talks to: this machine's loopback address, and the
// alias Docker gives a container for the machine it runs on (the runner uses it
// only after it has checked that the target is http://127.0.0.1:<port>).
const ALLOWED_HOSTS = ["127.0.0.1", "host.docker.internal"];
const TARGET = __ENV.TARGET || "http://127.0.0.1:8080";
const match = /^http:\/\/([^/:@?#]+):([0-9]{1,5})\/?$/.exec(TARGET);
if (!match || !ALLOWED_HOSTS.includes(match[1])) {
  throw new Error(`refused: the load test may only target this machine, not ${TARGET}`);
}
const SECRET = __ENV.WEBHOOK_SECRET || "";
if (SECRET === "") {
  throw new Error("WEBHOOK_SECRET is not set");
}
const RUN_ID = __ENV.RUN_ID || "manual";
const PROFILE = __ENV.PROFILE || "smoke";
const P95_MS = Number(__ENV.P95_MS || 500);

const FIXTURE = JSON.parse(open("../fixtures/pull_request.opened.json"));
const accepted = new Counter("lt_accepted");
const other = new Counter("lt_other_status");

// Scenario shapes, in requests per second. "all" runs them one after another.
const SHAPES = {
  smoke: { executor: "shared-iterations", vus: 1, iterations: 3, maxDuration: "30s" },
  ramp: {
    executor: "ramping-arrival-rate", startRate: 5, timeUnit: "1s", preAllocatedVUs: 50, maxVUs: 400,
    stages: [{ target: 100, duration: "20s" }, { target: 100, duration: "20s" }],
  },
  spike: {
    executor: "constant-arrival-rate", rate: 300, timeUnit: "1s", duration: "10s",
    preAllocatedVUs: 100, maxVUs: 600,
  },
  soak: { executor: "constant-arrival-rate", rate: 20, timeUnit: "1s", duration: "60s", preAllocatedVUs: 20, maxVUs: 100 },
};
const ORDER = ["ramp", "spike", "soak"];
const GAP_SECONDS = 15; // between scenarios of "all", for the queue to drain

function scenarios() {
  if (PROFILE !== "all") {
    if (!SHAPES[PROFILE]) throw new Error(`unknown PROFILE ${PROFILE}`);
    return { [PROFILE]: SHAPES[PROFILE] };
  }
  const out = {};
  let start = 0;
  for (const name of ORDER) {
    const shape = SHAPES[name];
    const length = name === "ramp" ? 40 : name === "spike" ? 10 : 60;
    out[name] = { ...shape, startTime: `${start}s` };
    start += length + GAP_SECONDS;
  }
  return out;
}

export const options = {
  scenarios: scenarios(),
  // 202 is the only status that counts as success here.
  thresholds: {
    http_req_failed: ["rate<0.001"],
    "http_req_duration{expected_response:true}": [`p(95)<${P95_MS}`],
    lt_accepted: ["count>0"],
    lt_other_status: ["count==0"],
  },
  summaryTrendStats: ["avg", "med", "p(90)", "p(95)", "p(99)", "max"],
  // No connection reuse limits, no proxy: it is a loopback request.
  noConnectionReuse: false,
};

http.setResponseCallback(http.expectedStatuses(202));

export default function () {
  // A pull request number and commit no other iteration uses.
  const number = 1_000_000 + exec.vu.idInTest * 1_000_000 + exec.vu.iterationInInstance;
  const sha = (crypto.sha1(`${RUN_ID}-${number}`, "hex") + "0000000000000000000000000000000000000000").slice(0, 40);
  const payload = JSON.parse(JSON.stringify(FIXTURE));
  payload.number = number;
  payload.pull_request.number = number;
  payload.pull_request.head.sha = sha;
  const body = JSON.stringify(payload);
  const signature = "sha256=" + crypto.hmac("sha256", SECRET, body, "hex");
  const response = http.post(`${TARGET}/webhooks/github`, body, {
    headers: {
      "Content-Type": "application/json",
      "X-GitHub-Event": "pull_request",
      "X-GitHub-Delivery": `lt-${RUN_ID}-${number}`,
      "X-Hub-Signature-256": signature,
    },
    tags: { name: "webhook" },
  });
  if (response.status === 202) accepted.add(1);
  else other.add(1);
}

export function handleSummary(data) {
  const out = __ENV.SUMMARY_FILE || "/out/summary.json";
  const count = (name) => (data.metrics[name] ? data.metrics[name].values.count : 0);
  const duration = data.metrics.http_req_duration ? data.metrics.http_req_duration.values : {};
  const lines = [
    `profile ${PROFILE}: ${count("http_reqs")} requests, ${count("lt_accepted")} accepted (202), ${count("lt_other_status")} other`,
    `latency ms: avg ${(duration.avg || 0).toFixed(1)}, p95 ${(duration["p(95)"] || 0).toFixed(1)}, p99 ${(duration["p(99)"] || 0).toFixed(1)}, max ${(duration.max || 0).toFixed(1)}`,
  ];
  return { [out]: JSON.stringify(data), stdout: lines.join("\n") + "\n" };
}

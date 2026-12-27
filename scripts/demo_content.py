"""Fills a new site with demo activity, so its dashboard, evals and experiments are not empty.

    ADMIN_TOKEN=... python scripts/demo_content.py https://tomato.example

Every number comes from a real call to the site's own models: about 60 with two providers, spread
out to stay inside free plans, which takes about 5 minutes. The requests are made up, so the teams
are named demo-*. It runs once: if those teams exist, it stops.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = sys.argv[1].rstrip("/")
ADMIN = os.environ["ADMIN_TOKEN"]
PAUSE_S = float(os.environ.get("PAUSE_S", "3"))
CASES = 8  # of the 24 in refund-claims, to spare the free plans

# Two versions of a prompt and two models, 8 cases each: 32 calls.
EVAL_MODELS = os.environ.get("EVAL_MODELS", "gemini/gemini-3.1-flash-lite,groq/openai/gpt-oss-20b")
CANDIDATE = os.environ.get("CANDIDATE", "gemini/gemini-3.5-flash-lite")
JUDGE = os.environ.get("JUDGE", "groq/openai/gpt-oss-120b")

SUPPORT = [
    "Write a one-line apology for a late food order.",
    "A customer asks how long a UPI refund usually takes. Answer in one sentence.",
    "Rewrite politely: your order is delayed because of rain.",
    "Sum up in five words: the curry leaked and the rice was cold.",
    "Turn this into a short ticket title: call me on 9876543210, my dosa never came.",
    "Write a one-line apology for a late food order.",
]
SEARCH = [
    "Which cuisine is a masala dosa? Answer in two words.",
    "Give three search tags for paneer tikka.",
    "Is rajma chawal vegetarian? Answer yes or no.",
    "Correct the spelling: chiken biriyani",
    "Which cuisine is a momo? Answer in two words.",
    "Give three search tags for filter coffee.",
    "Is butter chicken vegetarian? Answer yes or no.",
    "Correct the spelling: gulab jamoon",
]
MARKETING = [
    "Write a six-word tagline for a monsoon snacks offer.",
    "Write a push notification under 12 words for a lunch offer.",
]


def http(method: str, path: str, body=None, token: str = ADMIN, headers: dict | None = None):
    request = urllib.request.Request(
        BASE + path,
        None if body is None else json.dumps(body).encode(),
        {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "tomato-demo",
            **(headers or {}),
        },
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=180) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null")


def admin(method: str, path: str, body=None):
    status, data = http(method, "/api/admin/" + path, body)
    if status >= 400:
        sys.exit(f"{method} {path}: HTTP {status} {data}")
    return data


def team(name: str, **settings) -> tuple[str, str]:
    made = admin("POST", "teams", {"name": name, **settings})
    return made["id"], admin("POST", f"teams/{made['id']}/keys", {"name": "demo"})["api_key"]


def send(key: str, texts: list[str], label: str) -> None:
    done = 0
    for i, text in enumerate(texts):
        body = {"model": "auto", "messages": [{"role": "user", "content": text}]}
        status, _ = http(
            "POST", "/v1/chat/completions", body, key, {"X-Tomato-Session": f"{label}-{i}"}
        )
        done += status == 200
        time.sleep(PAUSE_S)
    print(f"{label}: {done} of {len(texts)} answered", flush=True)


def experiment(**fields) -> str:
    return admin("POST", "experiments", fields)["id"]


def main() -> int:
    if any(t["name"].startswith("demo-") for t in admin("GET", "teams")["teams"]):
        print("The demo teams exist already, so nothing was sent.")
        return 0

    support, support_key = team(
        "demo-support", policy="cheapest", budget_inr=200, blocked_topics=["politics"]
    )
    search, search_key = team("demo-search", policy="fastest", budget_inr=100, cache_enabled=False)
    _, marketing_key = team("demo-marketing", policy="best", budget_inr=50, budget_period="day")
    shadow = experiment(
        team_id=support, name="Would the stronger model help support?", kind="shadow",
        candidate=CANDIDATE, percent=100, judge_model=JUDGE, budget_inr=20,
    )  # fmt: skip
    ab = experiment(
        team_id=search, name="Search answers from the candidate", kind="ab",
        candidate=CANDIDATE, percent=50,
    )  # fmt: skip
    send(support_key, SUPPORT, "demo-support")
    send(search_key, SEARCH, "demo-search")
    send(marketing_key, MARKETING, "demo-marketing")
    time.sleep(max(PAUSE_S, 1) * 5)  # the last shadow copy and its judge
    for each in (shadow, ab):
        admin("POST", f"experiments/{each}/stop")

    cases = admin("GET", "evals/datasets/refund-claims")["cases"]
    fields = ("name", "variables", "expected")
    chosen = [{k: c[k] for k in fields} for c in cases[:: max(1, len(cases) // CASES)][:CASES]]
    dataset = "refund-claims-short"
    if all(d["name"] != dataset for d in admin("GET", "evals/datasets")["datasets"]):
        about = "Every third case of refund-claims, for a quick run."
        admin("POST", "evals/datasets", {"name": dataset, "description": about, "cases": chosen})
    run = admin("POST", "evals/runs", {
        "dataset": dataset, "prompt": "refund-claim", "versions": [1, 2],
        "models": EVAL_MODELS.split(","),
    })  # fmt: skip
    print(f"eval: {run['total']} calls", flush=True)
    deadline = time.time() + 1200
    while (result := admin("GET", f"evals/runs/{run['id']}"))["status"] in ("queued", "running"):
        if time.time() > deadline:
            sys.exit("The eval is still running. Look at it in /admin.")
        time.sleep(3)
    print(f"eval {result['status']}")
    for row in result["summary"]:
        print("  ", json.dumps(row))
    print("Look at the results in /admin before promoting anything. This script promotes nothing.")
    return result["status"] != "done"


if __name__ == "__main__":
    sys.exit(main())

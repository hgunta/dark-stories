"""Owner-only dashboard projections; read-only, bounded, no API spend client."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import base64
import json
import re
import httpx
from review_dashboard import agent_status as status
from review_dashboard import founder_summary as summary

FACTORY = "hgunta/dark-stories-factory"
GAME = "hgunta/dark-stories"
PUBLIC_PATHS = {"pulls?state=open&per_page=100", "actions/runs?per_page=30"}
PRIVATE_PATHS = {"pulls?state=open&per_page=100", "issues?state=open&per_page=100",
                 "actions/runs?per_page=30", "contents/control_center/agent_budget.json?ref=main"}
PRIVATE_PATHS.update(status.REPORT_PATHS.values())
PRIVATE_PATHS.add(summary.OUTCOME_PATH)
MARKER = re.compile(r"^\[PM:[a-z0-9-]+:[a-z0-9-]+\] (P[0-2]) ")


def public_get(path):
    if path not in PUBLIC_PATHS:
        raise ValueError("invalid public metadata path")
    # Never forward the private app token to the public game.
    with httpx.Client(timeout=8, follow_redirects=False) as client:
        r = client.get("https://api.github.com/repos/" + GAME + "/" + path,
                       headers={"Accept": "application/vnd.github+json", "User-Agent": "ctc-founder"})
        r.raise_for_status()
        return r.json()


def safe_read(reader, path):
    try:
        return reader(path)
    except Exception:
        # Deliberately don't display or log upstream responses, URLs or tokens.
        return None


def rows(value):
    return value if isinstance(value, list) and all(isinstance(x, dict) for x in value) else None


def number(x):
    return x if type(x) is int and x > 0 else None


def string(x):
    return x[:180] if isinstance(x, str) else ""


def date(x):
    if not isinstance(x, str):
        return ""
    try:
        d = datetime.fromisoformat(x.replace("Z", "+00:00"))
        return d.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if d.tzinfo else ""
    except ValueError:
        return ""


def head(p):
    h = p.get("head")
    return h if isinstance(h, dict) else {}


def ref(p):
    return string(head(p).get("ref"))


def link(repo, kind, n):
    return f"https://github.com/{repo}/{kind}/{n}"


def pr_item(repo, p):
    n = number(p.get("number"))
    return {"number": n, "title": string(p.get("title")) or "Untitled PR",
            "status": "Draft" if p.get("draft") is True else "Open",
            "url": link(repo, "pull", n), "time": date(p.get("updated_at") or p.get("created_at")),
            "repo": "Factory" if repo == FACTORY else "Game"}


def runs(value):
    return rows(value.get("workflow_runs")) if isinstance(value, dict) else None


def run_item(repo, run):
    n = number(run.get("id"))
    status = string(run.get("status"))
    conclusion = string(run.get("conclusion"))
    state = conclusion if status == "completed" and conclusion else status or "unknown"
    return {"title": string(run.get("name")) or "Workflow", "status": state,
            "url": link(repo, "actions/runs", n), "time": date(run.get("created_at")),
            "repo": "Factory" if repo == FACTORY else "Game"}


def budget(value):
    # Only display approved policy fields, never call an OpenAI endpoint or expose raw config.
    try:
        if value.get("encoding") != "base64":
            return None
        obj = json.loads(base64.b64decode(value["content"], validate=False))
        target, reserve, pm = (obj[k] for k in ("monthly_target_cents",
                        "existing_concept_reservation_cents", "new_paid_pm_limit_cents"))
        if any(type(v) is not int or v < 0 for v in (target, reserve, pm)) or reserve + pm > target:
            return None
        return {"target": f"${target/100:.2f}", "reserve": f"${reserve/100:.2f}",
                "pm": f"${pm/100:.2f}"}
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def count(data, n):
    return "Unavailable" if data is None else (">=" if len(data) >= 100 else "") + str(n)


def snapshot(private_get, public_reader=public_get):
    requests = [(private_get, "/repos/" + FACTORY + "/" + p) for p in sorted(PRIVATE_PATHS)]
    # Use explicit keys; public calls contain no private credentials.
    keys = sorted(PRIVATE_PATHS) + ["public:" + p for p in sorted(PUBLIC_PATHS)]
    requests += [(public_reader, p) for p in sorted(PUBLIC_PATHS)]
    with ThreadPoolExecutor(max_workers=9) as pool:
        values = dict(zip(keys, pool.map(lambda a: safe_read(*a), requests)))
    fp = rows(values["pulls?state=open&per_page=100"])
    gp = rows(values["public:pulls?state=open&per_page=100"])
    issues = rows(values["issues?state=open&per_page=100"])
    fr = runs(values["actions/runs?per_page=30"])
    gr = runs(values["public:actions/runs?per_page=30"])
    now = datetime.now(timezone.utc)
    qa_report = status.decode_report(values[status.REPORT_PATHS["qa"]], "qa", now)
    qa_source = "Live GitHub"
    qa_runs = gr
    if qa_runs is None and qa_report is not None:
        qa_runs = qa_report["workflow_runs"]
        qa_source = "Private relay · observed " + status.relative(qa_report["observed_at"], now)
    valid_fp = [p for p in fp or [] if number(p.get("number"))]
    valid_gp = [p for p in gp or [] if number(p.get("number"))]
    concepts = [p for p in valid_fp if ref(p).startswith("concept-daily/")]
    full = [p for p in valid_fp if ref(p).startswith("factory-v24/")]
    older = [p for p in valid_fp if ref(p).startswith(("factory-v", "factory/")) and p not in full]
    tasks = []
    for i in issues or []:
        title = string(i.get("title"))
        m = MARKER.match(title)
        if "pull_request" not in i and m and number(i.get("number")):
            tasks.append({"title": title[m.end():], "priority": m.group(1),
                          "number": i["number"], "key": title.split("]", 1)[0] + "]", "url": link(FACTORY, "issues", i["number"]),
                          "time": date(i.get("created_at"))})
    tasks.sort(key=lambda x: (x["priority"], x["number"]))
    approvals = [pr_item(FACTORY,p) for p in valid_fp if p not in concepts+full+older]
    approvals += [pr_item(GAME,p) for p in valid_gp]
    approvals.sort(key=lambda x: x["time"], reverse=True)
    workflow = []
    for repo, data in ((FACTORY, fr), (GAME, qa_runs)):
        workflow += [run_item(repo,r) for r in data or [] if number(r.get("id"))]
    workflow.sort(key=lambda x: x["time"], reverse=True)
    activity = workflow + [dict(x, title="Task: "+x["title"], status="Open", repo="Factory") for x in tasks]
    activity += [dict(pr_item(FACTORY,p), title="Concept: "+string(p.get("title"))) for p in concepts]
    activity += approvals
    activity.sort(key=lambda x: x["time"], reverse=True)
    agents = [
        status.workflow_agent("Product Manager", FACTORY, fr, "product manager", 16, now),
        status.workflow_agent("Mystery Studio", FACTORY, fr, "concept funnel", 17, now),
        status.qa_agent(qa_runs, qa_source, now, qa_report["observed_at"] if gr is None and qa_report else None),
    ]
    for key, title in (("engineering", "Engineering agent"), ("briefing", "Founder briefing")):
        report = status.decode_report(values[status.REPORT_PATHS[key]], key, now)
        agents.append(status.chat_agent(title, report, now))
        if report and report["last_run"]:
            activity.append({"title":title+": "+report["task"],"status":report["state"],
                             "url":"https://chatgpt.com/tasks","time":date(report["last_run"]),"repo":"ChatGPT report"})
    activity.sort(key=lambda x:x["time"], reverse=True)
    data = {"observed": status.local_time(now.isoformat(), now),
            "tasks":tasks[:20],"task_count":count(issues,len(tasks)),
            "approvals":approvals[:20],"approval_count":"Unavailable" if fp is None and gp is None else
                (("At least " if fp is None or gp is None or len(fp or [])>=100 or len(gp or [])>=100 else "")+str(len(approvals))),
            "concepts":count(fp,len(concepts)), "full":count(fp,len(full)), "older":count(fp,len(older)),
            "agents":agents,"activity":activity[:18],
            "budget":budget(values["contents/control_center/agent_budget.json?ref=main"]),
            "gaps":[label for label,value in (("Private PRs",fp),("Private issues",issues),("Private workflow runs",fr),
                     ("Public PRs",gp),("Public workflow runs",qa_runs)) if value is None]}
    data["overview"] = summary.build(data, tasks, approvals, concepts, full, older, fp, gp, issues, qa_runs, values[summary.OUTCOME_PATH], now)
    return data

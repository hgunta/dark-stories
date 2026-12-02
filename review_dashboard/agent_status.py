"""Read-only, bounded agent status relay. Reports are evidence, never instructions."""
import base64
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

REPORT_PATHS = {a: f"contents/agent_reports/{a}.json?ref=agent-status" for a in ("engineering", "briefing", "qa")}
STATES = {"scheduled", "running", "completed", "idle", "blocked", "failed"}
CI_STATES = {"success","failure","cancelled","timed_out","action_required","startup_failure","stale","skipped","neutral","in_progress","queued","requested","waiting","pending"}
PACIFIC = ZoneInfo("America/Los_Angeles")
GAME = "hgunta/dark-stories"


def parse(value):
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        d = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return d.astimezone(timezone.utc) if d.tzinfo else None
    except ValueError:
        return None


def relative(value, now):
    d = parse(value)
    if d is None:
        return "Not reported"
    seconds = (now-d).total_seconds()
    if seconds < -60:
        return "In the future"
    mins = max(0,int(seconds//60))
    if mins < 1:
        return "Just now"
    if mins < 60:
        return f"{mins} min ago"
    if mins < 1440:
        return f"{mins//60} hr ago"
    return f"{mins//1440} day{'s' if mins//1440 != 1 else ''} ago"


def local_time(value, now):
    d = parse(value)
    if d is None:
        return "Not reported"
    local = d.astimezone(PACIFIC)
    today = now.astimezone(PACIFIC).date()
    day = "Today" if local.date()==today else "Tomorrow" if local.date()==today+timedelta(days=1) else local.strftime("%b %d")
    return f"{day}, {local.strftime('%I:%M %p').lstrip('0')} PT"


def clean_text(v, maximum=180):
    return isinstance(v,str) and 0 < len(v) <= maximum and not any(ord(c)<32 for c in v)


def decode_report(value, agent, now):
    try:
        if not isinstance(value,dict) or value.get("encoding")!="base64" or not isinstance(value.get("content"),str) or len(value["content"])>100000:
            return None
        obj=json.loads(base64.b64decode(value["content"]))
        if not isinstance(obj,dict) or type(obj.get("schema")) is not int or obj["schema"]!=1 or obj.get("agent")!=agent:
            return None
        observed=parse(obj.get("observed_at"))
        if observed is None or observed>now+timedelta(minutes=5):
            return None
        if agent=="qa":
            if set(obj)!={"schema","agent","observed_at","workflow_runs"} or now-observed>timedelta(hours=36):
                return None
            rows=obj["workflow_runs"]
            if not isinstance(rows,list) or len(rows)>30 or not all(valid_run(r) for r in rows):
                return None
        else:
            if set(obj)!={"schema","agent","observed_at","state","last_run","next_run","task","blocker","source"} or obj["state"] not in STATES:
                return None
            if obj["source"] not in ("verified setup","agent report") or not all(clean_text(obj[k]) for k in ("task","blocker")):
                return None
            last=parse(obj["last_run"])
            if obj["last_run"] is not None and (last is None or last>observed+timedelta(minutes=5)):
                return None
            if obj["next_run"] is not None and parse(obj["next_run"]) is None:
                return None
        return obj
    except (TypeError,ValueError,KeyError):
        return None


def valid_run(r):
    return (isinstance(r,dict) and type(r.get("id")) is int and r["id"]>0
            and clean_text(r.get("name")) and parse(r.get("created_at")) is not None
            and clean_text(r.get("head_branch")) and clean_text(r.get("event"))
            and isinstance(r.get("status"),str) and r["status"] in CI_STATES|{"completed"}
            and (r.get("conclusion") is None or isinstance(r["conclusion"],str) and r["conclusion"] in CI_STATES))


def run_state(r):
    return r["conclusion"] if r["status"]=="completed" and r.get("conclusion") else r["status"]


def presence(mode, label, note):
    return {"mode": mode, "label": label, "note": note}


def chat_presence(report, observed, stale, now):
    if stale:
        return presence("unknown", "Status unknown", "Last report is overdue.")
    state = report["state"]
    fresh = now - observed <= timedelta(minutes=5) and report["source"] == "agent report"
    if state == "running":
        return presence("working", "Working", "Agent reported an active run within five minutes.") if fresh else presence("unknown", "Status unknown", "Running report is not recent enough.")
    if state in ("blocked", "failed"):
        return presence("blocked", "Needs attention", "Last agent report recorded a problem.")
    if state == "scheduled":
        return presence("waiting", "Scheduled", "Next run is scheduled; current execution is not confirmed.")
    return presence("waiting", "Run finished" if state == "completed" else "No work reported", "Waiting for the next scheduled check; see the last reported task and blocker.")


def workflow_presence(run, now, live=True):
    if not run or not live:
        return presence("unknown", "Status unknown", "No current workflow observation.")
    state = run_state(run)
    if state == "in_progress":
        return presence("working", "Working", "GitHub reports an active run.")
    if state in ("queued", "requested", "pending", "waiting"):
        return presence("waiting", "Queued", "A run is waiting to start.")
    if state in ("failure", "timed_out", "cancelled", "action_required", "startup_failure", "stale"):
        return presence("blocked", "Needs attention", "Last observed workflow needs review.")
    if now - parse(run["created_at"]) > timedelta(hours=36):
        return presence("unknown", "Status unknown", "Latest observed run is over 36 hours old.")
    if state in ("success", "neutral", "skipped"):
        return presence("waiting", "Run finished", "No active run observed in the sampled workflows; waits for its next trigger.")
    return presence("unknown", "Status unknown", "Workflow state is not conclusive.")


def chat_agent(title, report, now):
    base={"title":title,"url":"https://chatgpt.com/tasks","tone":"","status":"Awaiting report","last":"Not reported","next":"Not reported","task":"No report available","blocker":"Reporting source unavailable","source":"Private report","presence":presence("unknown","Status unknown","No agent report available.")}
    if not report:
        return base
    observed=parse(report["observed_at"])
    nxt=parse(report["next_run"])
    stale=now-observed>timedelta(hours=36) or (nxt and now>nxt+timedelta(hours=2)) or (report["state"]=="running" and now-observed>timedelta(hours=2))
    state=report["state"]
    return dict(base,status="Report overdue" if stale else state.capitalize(),
                tone="failure" if stale or state in ("blocked","failed") else "success" if state=="completed" else "",
                last=relative(report["last_run"],now) if report["last_run"] else "No run recorded",
                next=local_time(report["next_run"],now),task=report["task"],
                blocker="No fresh report; check ChatGPT task" if stale else report["blocker"],
                source=report["source"]+" · "+relative(report["observed_at"],now), presence=chat_presence(report, observed, stale, now))


def workflow_agent(title, repo, data, pattern, hour, now):
    next_run=now.replace(hour=hour,minute=0,second=0,microsecond=0)
    if next_run<=now:
        next_run+=timedelta(days=1)
    # Only PM accepts issue-triggered read-only backlog refreshes.
    is_pm = pattern == "product manager"
    events = ("schedule","workflow_dispatch","issues") if is_pm else ("schedule","workflow_dispatch")
    matches=[r for r in data or [] if valid_run(r) and pattern in r["name"].lower()
             and r["event"] in events and r["head_branch"]=="main"
             and not (r["event"]=="issues" and run_state(r) in ("skipped","cancelled"))]
    latest=max(matches,key=lambda r:parse(r["created_at"]),default=None)
    active=max((r for r in matches if run_state(r)=="in_progress"),key=lambda r:parse(r["created_at"]),default=None)
    observed_run=active or latest
    state=run_state(latest) if latest else "Unavailable" if data is None else "No operational run in sample"
    return {"title":title,"status":state.replace("_"," ").capitalize(),"tone":"success" if state=="success" else "failure" if state in ("failure","cancelled","timed_out") else "",
            "last":relative(latest["created_at"],now) if latest else "Not reported",
            "next":("On eligible backlog changes; fallback "+local_time(next_run.isoformat(),now)) if is_pm else local_time(next_run.isoformat(),now)+" (scheduled)",
            "task":latest["name"] if latest else "No run observed",
            "blocker":"Last run needs review" if state in ("failure","cancelled","timed_out") else "None reported" if latest else "No operational run available",
            "source":"Live GitHub workflow metadata","presence":workflow_presence(observed_run,now),"presence_task":("Backlog refresh (read-only)" if observed_run["event"]=="issues" else observed_run["name"]) if observed_run else "No run observed","presence_url":f"https://github.com/{repo}/actions/runs/{observed_run['id']}" if observed_run else f"https://github.com/{repo}/actions","url":f"https://github.com/{repo}/actions/runs/{latest['id']}" if latest else f"https://github.com/{repo}/actions"}


def qa_agent(data, source, now, observed_at=None):
    latest_by={}
    for r in data or []:
        if not valid_run(r) or not any(x in r["name"].lower() for x in ("test","qa","smoke","regression","font comparisons")):
            continue
        key=(r["name"],r["head_branch"])
        if key not in latest_by or parse(r["created_at"])>parse(latest_by[key]["created_at"]):
            latest_by[key]=r
    checks=sorted(latest_by.values(),key=lambda r:parse(r["created_at"]),reverse=True)
    independent=next((r for r in checks if "independent qa" in r["name"].lower()),None)
    latest=independent or (checks[0] if checks else None)
    failures=[r for r in checks if run_state(r) in ("failure","timed_out","cancelled","action_required","startup_failure","stale")]
    live=source=="Live GitHub" or (parse(observed_at) is not None and now-parse(observed_at)<=timedelta(minutes=5))
    # Historical latest-per-branch selection must not discard an older active rerun.
    eligible=[r for r in data or [] if valid_run(r) and any(x in r["name"].lower() for x in ("test","qa","smoke","regression","font comparisons"))]
    active=max((r for r in eligible if run_state(r)=="in_progress"),key=lambda r:parse(r["created_at"]),default=None)
    queued=max((r for r in eligible if run_state(r) in ("queued","requested","pending","waiting")),key=lambda r:parse(r["created_at"]),default=None)
    observed_run=active or queued or (failures[0] if failures else latest)
    office=workflow_presence(observed_run,now,live)
    if failures and live and not active and not queued:
        office=presence("blocked","Checks failed","One or more sampled checks need review; the agent is not necessarily failing.")
    if failures and not live:
        office=presence("unknown","Status unknown","Older report includes failed checks; current activity is not confirmed.")
    state="Checks need review" if failures else run_state(latest).replace("_"," ").capitalize() if latest else "Unavailable"
    return {"title":"QA","status":state,"tone":"failure" if failures else "success" if latest and run_state(latest)=="success" else "",
            "last":relative(latest["created_at"],now) if latest else "Not reported","next":"On qualifying pull requests",
            "task":latest["name"] if latest else "No test result available",
            "blocker":("; ".join(r["name"]+" ("+r["head_branch"]+")" for r in failures[:3])+(f" +{len(failures)-3} more" if len(failures)>3 else "")) if failures else "None in sampled checks" if latest else "No current QA data",
            "source":source if latest else "GitHub data unavailable","presence":office,"presence_task":observed_run["name"] if observed_run else "No test observed","presence_url":f"https://github.com/{GAME}/actions/runs/{observed_run['id']}" if observed_run else f"https://github.com/{GAME}/actions","url":f"https://github.com/{GAME}/actions/runs/{failures[0]['id'] if failures else latest['id']}" if latest else f"https://github.com/{GAME}/actions"}

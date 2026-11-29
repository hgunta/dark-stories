"""Decision-first, read-only founder summary; recommendations are deterministic."""
import base64
import json
import re
from review_dashboard import agent_status as status

OUTCOME_PATH = "contents/control_center/task_outcomes.json?ref=main"
FACTORY = "hgunta/dark-stories-factory"
GAME = "hgunta/dark-stories"
PREVIEW = "feature/pixel-case-stamp-frontend"
FAIL = {"failure","timed_out","cancelled","action_required","startup_failure","stale"}
MARKER = re.compile(r"^\[PM:[a-z0-9-]+:[a-z0-9-]+\]$")


def outcomes(value):
    """Reviewed evidence records, never inferred from a similar title or green CI alone."""
    try:
        if not isinstance(value,dict) or value.get("encoding")!="base64" or len(value.get("content",""))>50000:
            return {}
        doc=json.loads(base64.b64decode(value["content"]))
        if doc.get("schema")!=1 or not isinstance(doc.get("outcomes"),list):
            return {}
        valid={}
        for r in doc["outcomes"][:100]:
            if not isinstance(r,dict) or set(r)!={"issue","key","pr","run","summary","verified_at"}:
                continue
            if not all(type(r[k]) is int and r[k]>0 for k in ("issue","pr","run")):
                continue
            if not isinstance(r["key"],str) or not MARKER.fullmatch(r["key"]) or not status.clean_text(r["summary"]) or status.parse(r["verified_at"]) is None:
                continue
            valid[(r["issue"],r["key"])]=r
        return valid
    except (AttributeError,KeyError,ValueError,TypeError):
        return {}


def build(data,tasks,approvals,concepts,full,older,fp,gp,issues,qa_runs,raw_outcomes,now):
    done=outcomes(raw_outcomes)
    active=[]; completed=[]
    for t in tasks:
        r=done.get((t["number"],t.get("key")))
        if r and status.parse(r["verified_at"])<=now:
            completed.append(dict(t,summary=r["summary"],pr_url=f"https://github.com/{GAME}/pull/{r['pr']}",
                                  run_url=f"https://github.com/{GAME}/actions/runs/{r['run']}"))
        else:
            active.append(t)
    drafts=[p for p in approvals if p["status"]=="Draft"]
    review=[p for p in approvals if p["status"]!="Draft"]
    partial=fp is None or gp is None or len(fp or [])>=100 or len(gp or [])>=100
    task_partial=issues is None or len(issues)>=100
    need=[]
    if concepts:
        needs_work=sum("concept_needs_work" in str(p.get("title","")) for p in concepts)
        need.append({"title":f"Review {len(concepts)} mystery concept{'s' if len(concepts)!=1 else ''}",
                     "detail":f"{needs_work} marked as needing work. Shortlist only concepts with a fair, surprising twist." if needs_work else "Read the premises and critique; shortlist only strong ideas.",
                     "owner":"Your decision","action":"Review concepts","url":"/"})
    if full:
        need.append({"title":f"Review {len(full)} full mystery draft{'s' if len(full)!=1 else ''}","detail":"Playtest only candidates that passed the required checks; review is not publication.",
                     "owner":"Your decision","action":"Open mystery review","url":"/"})
    if review:
        need.append({"title":f"{len(review)} non-draft code proposal{'s' if len(review)!=1 else ''} to assess","detail":"Open for review, not verified merge-ready. Confirm scope and checks before approving.",
                     "owner":"Your decision","action":"See proposals","url":"#code-review"})
    if completed:
        need.append({"title":f"Close out {len(completed)} verified completed task{'s' if len(completed)!=1 else ''}","detail":"The recorded fix and regression result are available below. The issue remains open; no automatic closure.",
                     "owner":"Housekeeping","action":"See completed work","url":"#completed"})
    checks={}
    for r in qa_runs or []:
        if not status.valid_run(r): continue
        if r["head_branch"] not in ("main",PREVIEW): continue
        if r["head_branch"]=="main" and not (r["name"]=="Tests" and r["event"]=="push"): continue
        if r["head_branch"]==PREVIEW and not any(s in r["name"].lower() for s in ("test","qa","smoke","regression","font comparisons")): continue
        key=(r["head_branch"],r["name"])
        if key not in checks or status.parse(r["created_at"])>status.parse(checks[key]["created_at"]): checks[key]=r
    main=checks.get(("main","Tests"))
    preview=sorted([r for (b,_),r in checks.items() if b==PREVIEW],key=lambda r:status.parse(r["created_at"]),reverse=True)
    failed=[r for r in preview if status.run_state(r) in FAIL]
    def result(r): return status.run_state(r).replace("_"," ").capitalize()
    def card(r): return {"name":r["name"],"result":result(r),"url":f"https://github.com/{GAME}/actions/runs/{r['id']}","last":status.relative(r["created_at"],now)}
    work=[]
    if main and status.run_state(main) in FAIL:
        work.append({"title":"Investigate failed main regression tests","detail":"Engineering should reproduce and diagnose before a release.","url":card(main)["url"]})
    if failed:
        work.append({"title":f"Investigate {len(failed)} failed preview check{'s' if len(failed)!=1 else ''}","detail":"Separate genuine gameplay defects from stale test expectations. The preview is not production; not automatically assigned.","url":card(failed[0])["url"]})
    for t in active:
        work.append({"title":t["title"],"detail":f"{t['priority']} · proposed task, not proof of active execution","url":t["url"]})
    for a in data["agents"]:
        if a["title"] in ("Engineering agent","Founder briefing") and a["status"] in ("Report overdue","Awaiting report","Blocked","Failed"):
            work.append({"title":a["title"]+": "+a["status"],"detail":"Check the scheduled task and report connection; do not infer execution failure from missing data.","url":a["url"]})
    recent=[]
    if main: recent.append({"title":"Main regression tests: "+result(main),"detail":status.relative(main["created_at"],now)+" · repository tests, not production health","url":card(main)["url"]})
    for t in completed:
        recent.append({"title":t["summary"],"detail":"Verified completion · issue #"+str(t["number"])+" remains open","url":t["pr_url"]})
    for a in data["agents"]:
        if a["title"] in ("Product Manager","Mystery Studio"):
            recent.append({"title":a["title"]+": "+a["status"],"detail":a["last"]+" · workflow result; output may be skipped","url":a["url"]})
    return {"decisions":need,"work":work,"recent":recent[:5],"active":active,"completed":completed,
            "drafts":drafts,"review":review,"partial":partial,"task_partial":task_partial,
            "main":card(main) if main else None,"preview":[card(r) for r in preview[:10]],"failed_preview":len(failed),
            "concepts_known":fp is not None,"sources_incomplete":bool(data["gaps"]) or partial or task_partial}

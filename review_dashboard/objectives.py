"""Private founder objectives and a bounded PM planning contract (no model calls)."""
import re

PREFIX = "[Objective] "
MAX_OBJECTIVE = 3000
ROLES = {"product_manager","engineering","qa","mystery_studio","analytics"}
PRIORITIES = {"P0","P1","P2"}
STATES = {"ready","needs_founder_decision"}


def payload(objective):
    if isinstance(objective,str):
        objective=objective.replace("\r\n","\n").replace("\r","\n").strip()
    if not isinstance(objective,str) or not 1 <= len(objective) <= MAX_OBJECTIVE:
        raise ValueError("Describe your objective in 1–3000 characters.")
    title=" ".join(objective.split())[:100]
    return {"title":PREFIX+title,"body":"## Founder objective\n\n"+objective+
            "\n\n## Planning status\nAwaiting PM interpretation. This objective is not itself an engineering assignment or approval for production, spending, publication, privacy changes or main merges."}


def project(issues):
    if not isinstance(issues,list) or any(not isinstance(x,dict) for x in issues):
        return None
    result=[]
    for issue in issues:
        title=issue.get("title")
        n=issue.get("number")
        if ("pull_request" not in issue and isinstance(title,str) and title.startswith(PREFIX)
                and type(n) is int and n>0):
            result.append({"title":title[len(PREFIX):][:100],"number":n})
    return result[:30]


def text(value,limit):
    return isinstance(value,str) and 0<len(value.strip())<=limit


def validate_plan(plan):
    """Validate a proposed decomposition, not authorization or execution.

    Tasks are topologically ordered. Dependencies reference earlier task IDs.
    No generated prose becomes a command or approval.
    """
    if not isinstance(plan,dict) or set(plan)!={"objective_number","outcome","status","decision","tasks"}:
        raise ValueError("Invalid plan fields")
    if type(plan["objective_number"]) is not int or plan["objective_number"]<1 or not text(plan["outcome"],500):
        raise ValueError("Invalid objective or outcome")
    if plan["status"] not in STATES or not isinstance(plan["decision"],str) or len(plan["decision"])>500:
        raise ValueError("Invalid planning state")
    tasks=plan["tasks"]
    if not isinstance(tasks,list) or len(tasks)>12:
        raise ValueError("Invalid task count")
    if plan["status"]=="needs_founder_decision":
        if not plan["decision"].strip() or tasks:
            raise ValueError("Unresolved decisions cannot dispatch tasks")
        return plan
    if plan["decision"] or not tasks:
        raise ValueError("Ready plan requires tasks and no outstanding decision")
    seen=set()
    for t in tasks:
        if not isinstance(t,dict) or set(t)!={"id","title","owner","priority","depends_on","acceptance","subtasks"}:
            raise ValueError("Invalid task fields")
        key=t["id"]
        if not isinstance(key,str) or not re.fullmatch(r"T[1-9][0-9]?",key) or key in seen:
            raise ValueError("Invalid task ID")
        if not text(t["title"],180) or t["owner"] not in ROLES or t["priority"] not in PRIORITIES:
            raise ValueError("Invalid task description")
        deps=t["depends_on"]
        if not isinstance(deps,list) or any(not isinstance(d,str) or d not in seen for d in deps) or len(set(deps))!=len(deps):
            raise ValueError("Dependencies must refer to earlier tasks")
        for k,minimum,maximum in (("acceptance",1,5),("subtasks",0,6)):
            items=t[k]
            if not isinstance(items,list) or not minimum<=len(items)<=maximum or any(not text(x,300) for x in items):
                raise ValueError("Invalid acceptance criteria or subtasks")
        seen.add(key)
    return plan

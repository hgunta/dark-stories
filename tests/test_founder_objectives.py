from fastapi.testclient import TestClient
import pytest
from review_dashboard import app as web
from review_dashboard.objectives import payload,project,validate_plan


def test_objective_routes_owner_csrf_and_private_write(monkeypatch):
    calls=[]
    def github(token,path,**kw):
        calls.append((path,kw))
        if kw.get("method")=="POST":
            return {"number":123}
        return [{"number":123,"title":"[Objective] Improve moderator","state":"open"}, {"number":4,"title":"Other"}]
    monkeypatch.setattr(web,"_github",github)
    monkeypatch.setattr(web,"_authorized_session",lambda _:None)
    client=TestClient(web.app,follow_redirects=False)
    assert client.get("/founder/objectives").status_code==303
    assert client.post("/founder/objectives",data={"csrf":"x","objective":"test"}).status_code==303
    assert not calls
    monkeypatch.setattr(web,"_authorized_session",lambda _:{"token":"test","csrf":"ok"})
    assert client.post("/founder/objectives",data={"csrf":"x","objective":"test"}).status_code==403
    assert not calls
    assert client.post("/founder/objectives",data={"csrf":"ok","objective":"  "}).status_code==400
    assert not calls
    response=client.post("/founder/objectives",data={"csrf":"ok","objective":"Improve moderator"})
    assert response.status_code==303
    path,kw=calls.pop()
    assert path=="/repos/hgunta/dark-stories-factory/issues"
    assert kw["method"]=="POST" and kw["payload"]["title"]=="[Objective] Improve moderator"
    response=client.get("/founder/objectives")
    assert response.status_code==200 and "Improve moderator" in response.text
    assert "Objective Inbox" in response.text and "no-store" in {part.strip() for part in response.headers["cache-control"].split(",")}


def test_plan_requires_outcome_criteria_and_valid_dependency_order():
    first={"id":"T1","title":"Measure baseline","owner":"analytics","priority":"P1",
           "depends_on":[],"acceptance":["Record solve rate"],"subtasks":[]}
    second=dict(first,id="T2",title="Improve moderator",owner="engineering",depends_on=["T1"])
    plan={"objective_number":123,"outcome":"Improve solve experience","status":"ready","decision":"","tasks":[first,second]}
    assert validate_plan(plan)==plan
    with pytest.raises(ValueError): validate_plan(dict(plan,tasks=[second,first]))
    with pytest.raises(ValueError): validate_plan(dict(plan,tasks=[dict(first,acceptance=[])]))
    with pytest.raises(ValueError): validate_plan(dict(plan,status="needs_founder_decision",decision="Which metric?"))
    assert validate_plan(dict(plan,status="needs_founder_decision",decision="Which metric?",tasks=[]))
    assert project(None) is None
    with pytest.raises(ValueError): payload("x"*3001)


def test_browser_multiline_objective_at_limit():
    objective="x"*1499+"\r\n"+"y"*1500
    assert "x"*1499+"\n"+"y"*1500 in payload(objective)["body"]
    with pytest.raises(ValueError): payload(objective+"z")


def test_projection_retains_all_objectives_and_shares_explicit_tasks():
    rows=[{"number":i,"title":"[Objective] Improve","state":"open"} for i in range(1,42)]
    rows += [
        {"number":90,"title":"[PM:objective-2:verify] P1 Verify transcript","state":"open",
         "body":"Parent objective #2; duplicate request #1; related work.",
         "user":{"login":"hgunta"}},
        {"number":91,"title":"[PM:objective-2:check] P2 Check results","state":"closed"},
        {"number":92,"title":"[PM:objective-3:verify] P0 unrelated PR","state":"open","pull_request":{}},
        {"number":93,"title":"[PM:objective-4:verify] P1 Other task","state":"open",
         "body":"Parent objective #4; duplicate request #3;","user":{"login":"other"}},
    ]
    result=project(rows)
    assert len(result)==41
    assert result[0]["duplicate_of"]==2 and result[0]["tasks"]==result[1]["tasks"]
    assert result[1]["tasks"][1]["status"]=="Closed — outcome not verified"
    assert result[2]["duplicate_of"] is None and result[2]["tasks"]==[]
    assert result[40]["number"]==41


def test_task_detail_requires_owner_and_shows_escaped_sample(monkeypatch):
    calls=[]
    def github(token,path,**kw):
        calls.append(path)
        if "comments?" in path:
            return [{"user":{"login":"hgunta"},"body":"QA note <script>never execute</script>"},
                    {"user":{"login":"other"},"body":"untrusted update"}]
        return {"number":86,"title":"[PM:objective-85:verify] P1 Verify transcript","state":"open"}
    monkeypatch.setattr(web,"_github",github)
    monkeypatch.setattr(web,"_authorized_session",lambda _:None)
    client=TestClient(web.app,follow_redirects=False)
    assert client.get("/founder/objectives/task/86").status_code==303 and not calls
    monkeypatch.setattr(web,"_authorized_session",lambda _:{"token":"test","csrf":"ok"})
    response=client.get("/founder/objectives/task/86")
    assert response.status_code==200
    assert "QA note &lt;script&gt;" in response.text
    assert "untrusted update" not in response.text
    assert "outcome not verified" in response.text
    assert client.get("/founder/objectives/task/87").status_code==404


def test_consolidation_keeps_tasks_previously_filed_under_either_objective():
    rows=[{"number":1,"title":"[Objective] Verify","state":"open"},
          {"number":2,"title":"[Objective] Check","state":"open"},
          {"number":3,"title":"[PM:objective-1:prior] P1 Earlier task","state":"closed"},
          {"number":4,"title":"[PM:objective-2:verify] P1 Shared task","state":"open",
           "body":"Parent objective #2; duplicate request #1; related work.",
           "user":{"login":"hgunta"}}]
    result=project(rows)
    assert [t["number"] for t in result[0]["tasks"]]==[3,4]
    assert result[0]["tasks"]==result[1]["tasks"]
    assert result[1]["tasks"][0]["status"]=="Closed — outcome not verified"

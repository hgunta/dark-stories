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
        return [{"number":123,"title":"[Objective] Improve moderator"}, {"number":4,"title":"Other"}]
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

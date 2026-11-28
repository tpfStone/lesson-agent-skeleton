import asyncio
import json
import pytest
from fastapi.testclient import TestClient
from lesson_agent.web import create_app
from lesson_agent.product_service import ProductService
from lesson_agent.product_contracts import Conditions,TaskSpec


@pytest.fixture
def setup(tmp_path):
    service=ProductService(tmp_path/"web.sqlite3")
    alice=service.store.issue_token("alice")
    bob=service.store.issue_token("bob")
    app=create_app(service,start_worker=False)
    with TestClient(app) as client:
        yield service,client,{"Authorization":"Bearer "+alice},{"Authorization":"Bearer "+bob}


def create(client,headers):
    task=TaskSpec(conditions=Conditions(subject="科学",grade="五",topic="蒸发"))
    response=client.post("/api/tasks",headers=headers,json={"task":task.model_dump(mode="json"),"idempotency_key":"api-1"})
    assert response.status_code==201,response.text
    return response.json()["run_id"]


def test_api_auth_and_resource_isolation(setup):
    service,client,a,b=setup
    assert client.get("/api/tasks").status_code==401
    assert client.get("/api/meta",headers=a).status_code==200
    rid=create(client,a)
    asyncio.run(service.execute(rid))
    summary=client.get("/api/tasks/"+rid,headers=a).json()
    vid=summary["versions"][0]["version_id"]
    for path in (f"/api/tasks/{rid}",f"/api/versions/{vid}",f"/api/tasks/{rid}/exports/json",f"/api/tasks/{rid}/exports/docx"):
        assert client.get(path,headers=b).status_code==404
        assert client.get(path,headers=a).status_code==200
    for action in ("cancel","confirm","exports/docx"):
        assert client.post(f"/api/tasks/{rid}/{action}",headers=b,json={}).status_code==404
    assert client.delete(f"/api/tasks/{rid}",headers=b).status_code==404
    assert client.post(f"/api/tasks/{rid}/confirm",headers=a,json={}).status_code==200
    assert client.get(f"/api/tasks/{rid}",headers=a).json()["teacher_status"]=="confirmed"
    assert client.get("/api/tasks",headers=b).json()["tasks"]==[]


def test_input_errors_origin_and_static_csp(setup):
    service,client,a,b=setup
    result=client.post("/api/tasks",headers=a,json={"task":{"conditions":{"subject":"","grade":"五","topic":"蒸发"}},"idempotency_key":"bad"})
    assert result.status_code==422
    assert any("subject" in e["loc"] for e in result.json()["detail"])
    assert client.post("/api/tasks",headers={**a,"Origin":"https://evil.example"},json={}).status_code==403
    page=client.get("/")
    assert page.status_code==200
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert "no-store" in page.headers["cache-control"]
    assert client.get("/product_store.py").status_code==404


def test_upload_ownership_original_and_deleted_source(setup):
    service,client,a,b=setup
    rid=create(client,a)
    asyncio.run(service.execute(rid))
    raw=client.get(f"/api/tasks/{rid}/exports/docx",headers=a).content
    result=client.post("/api/uploads",headers={**a,"X-Filename":"lesson.docx"},content=raw)
    assert result.status_code==201,result.text
    source_id=result.json()["source_id"]
    assert client.get(f"/api/uploads/{source_id}",headers=b).status_code==404
    assert client.get(f"/api/uploads/{source_id}/original",headers=b).status_code==404
    assert client.get(f"/api/uploads/{source_id}/original",headers=a).content==raw
    assert client.delete(f"/api/uploads/{source_id}",headers=b).status_code==404
    assert client.delete(f"/api/uploads/{source_id}",headers=a).status_code==200
    assert client.get(f"/api/uploads/{source_id}",headers=a).status_code==404


def test_background_task_survives_request(setup):
    service,_,a,_=setup
    app=create_app(service,start_worker=True)
    with TestClient(app) as client:
        rid=create(client,a)
        import time
        deadline=time.monotonic()+5
        while time.monotonic()<deadline:
            data=client.get(f"/api/tasks/{rid}",headers=a).json()
            if data["status"]=="completed":
                break
            time.sleep(.04)
        assert data["status"]=="completed",data["reason"]
        assert len(data["exports"])==3

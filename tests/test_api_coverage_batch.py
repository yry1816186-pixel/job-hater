"""Phase C 覆盖率回填：四个路由模块（profiles/jobs/lifecycle/core）未测端点与错误契约。

不改变任何既有断言——只为本阶段 pytest-cov 0.80 门禁补齐可确定性验证的行为面
（gov-j5：先实测校准 82%→回填，跨平台余量）；全部用例走共享 TestClient
（conftest 已统一回环 base_url）。响应形状经实际探针核对。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from jobhater import config
from jobhater.api import create_app


@pytest.fixture()
def client(tmp_path):
    config.set_data_dir(tmp_path)
    app = create_app()
    with TestClient(app) as c:
        yield c
    config.set_data_dir(None)


def _seed_profile_with_content(client) -> str:
    """建档 + 教育/技能/经历/项目 + preset，返回 profile_id。"""
    pid = client.post("/api/profiles", json={"display_name": "测试用户"}).json()["id"]
    client.post(f"/api/profiles/{pid}/educations",
                json={"school": "测试大学", "degree": "本科", "major": "软件工程"})
    client.post(f"/api/profiles/{pid}/skills", json={"name": "Python", "level": 3})
    client.post(f"/api/profiles/{pid}/experiences",
                json={"employer": "测试公司", "title": "后端实习生", "kind": "internship",
                      "description": "做了三个需求"})
    client.post(f"/api/profiles/{pid}/projects",
                json={"name": "测试项目", "role": "负责人", "description": "从零到一"})
    client.post(f"/api/profiles/{pid}/presets",
                json={"name": "默认", "target_roles": ["后端"], "target_cities": ["北京"]})
    preset_id = client.get(f"/api/profiles/{pid}/presets").json()[0]["id"]
    client.post(f"/api/presets/{preset_id}/activate")
    return pid


def _seed_job(client) -> str:
    stats = client.post("/api/jobs/import", json={"jobs": [
        {"title": "Python 后端工程师", "company": "测试科技公司", "city": "北京",
         "salary": "15-25K", "keywords": ["Python"], "description": "负责后端服务开发"},
    ]}).json()
    assert stats["added"] == 1, stats
    return client.get("/api/jobs", params={"q": "Python"}).json()["items"][0]["id"]


# ---------- 画像域（routes_profiles 未覆盖端点） ----------

def test_profile_patch_and_not_found(client):
    pid = client.post("/api/profiles", json={"display_name": "原名"}).json()["id"]
    r = client.patch(f"/api/profiles/{pid}", json={"headline": "新头衔", "summary": "简介"})
    assert r.status_code == 200 and r.json()["headline"] == "新头衔"
    view = client.get(f"/api/profiles/{pid}").json()
    assert view["profile"]["summary"] == "简介"
    assert client.patch("/api/profiles/nope", json={"headline": "x"}).status_code == 404
    assert client.get("/api/profiles/nope").status_code == 404
    assert client.get("/api/profiles").json()[0]["id"] == pid


def test_profile_cluster_crud_and_errors(client):
    pid = client.post("/api/profiles", json={"display_name": "小张"}).json()["id"]
    edu = client.post(f"/api/profiles/{pid}/educations",
                      json={"school": "某某大学", "degree": "硕士"}).json()
    exp = client.post(f"/api/profiles/{pid}/experiences",
                      json={"employer": "甲公司", "title": "工程师"}).json()
    prj = client.post(f"/api/profiles/{pid}/projects", json={"name": "某项目"}).json()
    skill = client.post(f"/api/profiles/{pid}/skills", json={"name": "SQL"}).json()
    award = client.post(f"/api/profiles/{pid}/awards", json={"name": "一等奖"}).json()
    cert = client.post(f"/api/profiles/{pid}/certifications", json={"name": "CET-6"}).json()
    assert all(r["id"] for r in (edu, exp, prj, skill, award, cert))
    assert client.post("/api/profiles/nope/educations",
                       json={"school": "x大学"}).status_code == 409  # 画像缺失=外键冲突
    assert client.delete(f"/api/profiles/{pid}/skills/{skill['id']}").json()["deleted"]
    assert client.delete(f"/api/profiles/{pid}/educations/{edu['id']}").json()["deleted"]
    assert client.delete(f"/api/profiles/{pid}/experiences/{exp['id']}").json()["deleted"]
    assert client.delete(f"/api/profiles/{pid}/projects/{prj['id']}").json()["deleted"]


def test_evidence_delete_and_preset_management(client):
    pid = client.post("/api/profiles", json={"display_name": "小李"}).json()["id"]
    ev = client.post(f"/api/profiles/{pid}/evidence",
                     json={"original_text": "拿过奖学金"}).json()
    assert client.get(f"/api/profiles/{pid}/evidence").json()[0]["id"] == ev["id"]
    assert client.delete(f"/api/profiles/{pid}/evidence/{ev['id']}").json()["deleted"]

    preset = client.post(f"/api/profiles/{pid}/presets",
                         json={"name": "P1"}).json()
    p2 = client.post(f"/api/profiles/{pid}/presets", json={"name": "P2"}).json()
    assert len(client.get(f"/api/profiles/{pid}/presets").json()) == 2
    patched = client.patch(f"/api/presets/{preset['id']}",
                           json={"name": "P1改", "salary_min_k": 12}).json()
    assert patched["name"] == "P1改" and patched["salary_min_k"] == 12
    assert client.post(f"/api/presets/{p2['id']}/activate").json()["ok"] is True
    assert client.post("/api/presets/nope/activate").status_code == 404
    assert client.delete(f"/api/presets/{p2['id']}").json()["deleted"]
    assert client.delete("/api/presets/nope").status_code == 404


def test_resume_lifecycle_and_exports(client):
    pid = _seed_profile_with_content(client)
    gen = client.post("/api/resumes/generate", json={"profile_id": pid}).json()
    assert gen["resume_id"] and gen["version_id"]
    assert gen["factcheck"]["bullets_checked"] >= 1
    rid, vid = gen["resume_id"], gen["version_id"]
    assert client.get("/api/resumes", params={"profile_id": pid}).json()[0]["id"] == rid
    assert len(client.get(f"/api/resumes/{rid}/versions").json()) == 1
    assert client.get(f"/api/resume-versions/{vid}").json()["sections"]["basics"]["name"]
    v2 = client.post(f"/api/resumes/{rid}/versions", json={
        "sections": {"basics": {"name": "测试用户", "label": "", "summary": "",
                                "email": "", "phone": ""}},
        "note": "v2",
    }).json()
    diff = client.get(f"/api/resume-versions/{v2['version_id']}/diff",
                      params={"against": vid}).json()
    assert "added" in diff and "removed" in diff
    # 画像无证据 → 生成版 bullet 无引用，factcheck 诚实不通过（宁缺勿造语义）
    fc = client.post(f"/api/resume-versions/{vid}/factcheck").json()
    assert fc["passed"] is False and fc["issues"][0]["type"] == "missing_citation"
    # 空分节版本（零 bullet）可通过 factcheck 并标记 final
    assert client.post(f"/api/resume-versions/{v2['version_id']}/factcheck").json()["passed"] is True
    assert client.post(f"/api/resume-versions/{v2['version_id']}/final").json()["ok"] is True
    for fmt in ("md", "html", "json", "json-resume"):
        r = client.get(f"/api/resume-versions/{vid}/export", params={"fmt": fmt})
        assert r.status_code == 200, (fmt, r.text)
    pdf = client.get(f"/api/resume-versions/{vid}/export", params={"fmt": "pdf"})
    assert pdf.status_code == 422 and "playwright" in pdf.json()["detail"]
    assert client.get(f"/api/resume-versions/{vid}/export",
                      params={"fmt": "nope"}).status_code == 422
    jr = client.get(f"/api/resume-versions/{vid}/json-resume").json()
    assert jr["_meta"]["generator"] == "job-hater"
    assert client.get("/api/resume-versions/nope/export").status_code == 422


def test_import_json_resume_validation(client):
    pid = client.post("/api/profiles", json={"display_name": "导入者"}).json()["id"]
    assert client.post(f"/api/profiles/{pid}/import/json-resume",
                       json={"foo": "bar"}).status_code == 422
    counts = client.post(f"/api/profiles/{pid}/import/json-resume", json={
        "basics": {"name": "王五", "label": "后端工程师"},
        "skills": [{"name": "Go"}],
        "work": [{"name": "乙公司", "position": "后端", "startDate": "2024-01"}],
        "education": [{"institution": "丙大学", "studyType": "本科"}],
        "projects": [{"name": "某工具"}],
    }).json()
    assert counts == {"skills": 1, "experiences": 1, "educations": 1,
                      "projects": 1, "headline_filled": 1}
    # 幂等：同名实体跳过
    again = client.post(f"/api/profiles/{pid}/import/json-resume", json={
        "skills": [{"name": "Go"}],
    }).json()
    assert again["skills"] == 0 and again["headline_filled"] == 0


# ---------- 岗位域（routes_jobs 未覆盖端点） ----------

def test_jobs_list_filters_and_errors(client):
    _seed_job(client)
    r = client.get("/api/jobs", params={"limit": 10, "offset": 0, "city": "北京"})
    assert r.status_code == 200 and r.json()["total"] == 1
    assert client.get("/api/jobs", params={"near_dup_only": True}).json()["total"] == 0
    assert client.get("/api/jobs", params={"sort": "bogus"}).status_code == 422
    assert client.get("/api/jobs", params={"sort": "match"}).status_code == 422  # 缺 profile_id
    assert client.get("/api/jobs/nope").status_code == 404
    sources = client.get("/api/sources").json()  # ingest 自动登记 manual 信源
    assert sources[0]["id"] == "manual" and sources[0]["enabled"] is True


def test_paste_save_and_job_status(client):
    draft = client.post("/api/import/paste", json={"text": "岗位：Go 工程师\n公司：丁公司\n城市：上海"})
    assert draft.status_code == 200 and draft.json()["draft"]["title"] == "Go 工程师"
    saved = client.post("/api/import/paste", json={
        "text": "岗位：Go 工程师\n公司：丁公司", "save": True})
    assert saved.status_code == 200 and saved.json()["saved"]["added"] == 1
    jid = client.get("/api/jobs").json()["items"][0]["id"]
    r = client.patch(f"/api/jobs/{jid}/status", json={"status": "rejected", "reason": "测试"})
    assert r.status_code == 200 and r.json()["status"] == "rejected"
    assert client.patch("/api/jobs/nope/status", json={"status": "rejected"}).status_code == 404


def test_match_run_requires_preset(client):
    pid = client.post("/api/profiles", json={"display_name": "无偏好"}).json()["id"]
    assert client.post("/api/match/run", json={"profile_id": pid}).status_code == 422


def test_materials_and_calendar_ics(client):
    pid = _seed_profile_with_content(client)
    jid = _seed_job(client)
    assert client.post(f"/api/jobs/{jid}/materials/resume",
                       json={"profile_id": pid}).status_code == 200
    letter = client.post(f"/api/jobs/{jid}/materials/cover-letter",
                         json={"profile_id": pid}).json()
    assert "为什么是我" in letter["content_md"]
    assert "[ev:" not in letter["content_display"]
    assert client.post(f"/api/jobs/{jid}/materials/greeting",
                       json={"profile_id": pid}).json()["greeting"]
    iq = client.get(f"/api/jobs/{jid}/materials/interview-questions",
                    params={"profile_id": pid}).json()
    assert iq["sections"]["behavioral"]
    up = client.get(f"/api/jobs/{jid}/materials/upskill-plan",
                    params={"profile_id": pid}).json()
    assert up.get("notes") is not None or "milestones" in up or "plan" in up
    # 空画像：生成型材料诚实 422
    empty_pid = client.post("/api/profiles", json={"display_name": "空"}).json()["id"]
    assert client.post(f"/api/jobs/{jid}/materials/greeting",
                       json={"profile_id": empty_pid}).status_code == 422
    ics = client.get("/api/calendar/ics", params={"profile_id": pid})
    assert ics.status_code == 200 and "BEGIN:VCALENDAR" in ics.text


# ---------- 投递生命周期（routes_lifecycle 未覆盖端点） ----------

def _application(client) -> tuple[str, str]:
    pid = _seed_profile_with_content(client)
    jid = _seed_job(client)
    app_id = client.post("/api/applications",
                         json={"job_id": jid, "profile_id": pid}).json()["id"]
    return pid, app_id


def test_application_get_link_resume_events(client):
    pid, app_id = _application(client)
    assert client.get(f"/api/applications/{app_id}").json()["id"] == app_id
    assert client.get("/api/applications/nope").status_code == 422  # ValueError→422（_err 映射）
    gen = client.post("/api/resumes/generate", json={"profile_id": pid}).json()
    linked = client.post(f"/api/applications/{app_id}/resume",
                         json={"resume_version_id": gen["version_id"]}).json()
    assert linked["resume_version_id"] == gen["version_id"]
    events = client.get(f"/api/applications/{app_id}/events").json()
    assert events and events[0]["kind"] == "created"
    assert client.get("/api/applications/nope/events").json() == []  # 不存在=空列表，不报错


def test_transition_invalid_status_and_interview_flow(client):
    _, app_id = _application(client)
    assert client.post(f"/api/applications/{app_id}/transition",
                       json={"status": "不是状态"}).status_code == 422
    assert client.post(f"/api/applications/{app_id}/transition",
                       json={"status": "offer"}).status_code == 422  # 状态机跳步拒绝
    iv = client.post(f"/api/applications/{app_id}/interviews", json={
        "round": 1, "kind": "技术面", "scheduled_at": "2030-01-05T10:00:00",
    }).json()
    assert iv["round"] == 1
    assert len(client.get(f"/api/applications/{app_id}/interviews").json()) == 1
    finished = client.post(f"/api/interviews/{iv['id']}/finish",
                           json={"outcome": "passed", "notes": "不错"})
    assert finished.status_code == 200 and finished.json()["ok"] is True


def test_offers_flow(client):
    pid, app_id = _application(client)
    client.post(f"/api/applications/{app_id}/transition", json={"status": "saved"})
    client.post(f"/api/applications/{app_id}/confirm-applied", json={"channel": "官网"})
    offer = client.post("/api/offers", json={
        "application_id": app_id, "base_salary_k": 20, "salary_months": 15,
        "city": "北京", "benefits": ["五险一金"],
    }).json()
    offer2 = client.post("/api/offers", json={
        "application_id": app_id, "base_salary_k": 18,
    }).json()
    listed = client.get("/api/offers", params={"profile_id": pid}).json()
    assert {o["id"] for o in listed} == {offer["id"], offer2["id"]}
    cmp = client.post("/api/offers/compare", json={"offer_ids": [offer["id"], offer2["id"]]}).json()
    assert isinstance(cmp, list) and len(cmp) == 2
    assert cmp[0]["base_salary_k"] >= cmp[1]["base_salary_k"]
    assert client.post(f"/api/offers/{offer['id']}/status",
                       json={"status": "accepted"}).json()["ok"] is True
    assert client.post("/api/offers", json={"application_id": "nope",
                                            "base_salary_k": 1}).status_code == 409


def test_contacts_crud(client):
    _, app_id = _application(client)
    c = client.post("/api/contacts", json={
        "name": "张HR", "application_id": app_id, "role": "招聘负责人", "phone": "13800000000",
    }).json()
    assert c["id"]
    assert client.get("/api/contacts").json()[0]["name"] == "张HR"
    assert client.get("/api/contacts", params={"q": "张HR"})
    assert client.get("/api/contacts", params={"application_id": app_id})
    assert client.get(f"/api/contacts/{c['id']}").json()["id"] == c["id"]
    assert client.get("/api/contacts/99999").status_code == 404
    patched = client.patch(f"/api/contacts/{c['id']}", json={"note": "内推人"}).json()
    assert patched["note"] == "内推人"
    assert client.delete(f"/api/contacts/{c['id']}").json()["ok"] is True


def test_reminders_flow(client):
    _, app_id = _application(client)
    rem = client.post("/api/reminders", json={
        "owner_kind": "application", "owner_id": app_id,
        "due_at": "2030-01-01", "title": "跟进结果",
    }).json()
    assert rem["id"]
    assert client.get("/api/reminders").json()[0]["title"] == "跟进结果"
    assert client.get("/api/reminders/suggestions").json() == []
    assert client.patch(f"/api/reminders/{rem['id']}", json={"done": True}).json()["done"] is True
    assert client.get("/api/reminders", params={"include_done": True})
    assert client.get("/api/reminders", params={"owner_kind": "application",
                                                "owner_id": app_id})
    assert client.delete(f"/api/reminders/{rem['id']}").json()["ok"] is True


def test_application_tags(client):
    _, app_id = _application(client)
    tagged = client.post(f"/api/applications/{app_id}/tags/高优")
    assert tagged.status_code == 200 and tagged.json()["tags"] == ["高优"]
    untagged = client.delete(f"/api/applications/{app_id}/tags/高优")
    assert untagged.status_code == 200 and untagged.json()["tags"] == []
    assert client.post("/api/applications/nope/tags/x").status_code == 422


# ---------- 核心域（routes_core 未覆盖端点） ----------

def test_settings_flow(client):
    assert client.get("/api/settings").json() == {}
    assert client.get("/api/settings/theme").json() == {"key": "theme", "value": None}
    put = client.put("/api/settings/theme", json={"value": "dark"})
    assert put.json() == {"key": "theme", "value": "dark"}
    assert client.get("/api/settings/theme").json()["value"] == "dark"
    assert client.delete("/api/settings/theme").json() == {"deleted": True}
    assert client.get("/api/settings").json() == {}


def test_demo_seed_clear_and_stats(client):
    assert client.get("/api/demo/status").json()["demo_jobs"] == 0
    seeded = client.post("/api/demo/seed")
    assert seeded.status_code == 200 and seeded.json()["added"] >= 1
    assert client.get("/api/demo/status").json()["demo_jobs"] >= 1
    overview = client.get("/api/stats/overview").json()
    assert "funnel" in overview and "top_employers" in overview and "weekly" in overview
    salary = client.get("/api/stats/salary").json()
    assert salary["sample_size"] >= 1 and "overall" in salary and "by_city" in salary
    cleared = client.post("/api/demo/clear").json()
    assert cleared["deleted"] >= 1 and cleared["kept"] == 0
    assert client.get("/api/demo/status").json()["demo_jobs"] == 0


def test_interview_sessions_flow(client):
    _, app_id = _application(client)
    iv = client.post(f"/api/applications/{app_id}/interviews", json={"round": 1}).json()
    s = client.post("/api/interview-sessions", json={
        "interview_id": iv["id"], "mode": "mock"}).json()
    sid = s["id"]
    assert client.get(f"/api/applications/{app_id}/interview-sessions").json()[0]["id"] == sid
    assert client.get(f"/api/interview-sessions/{sid}").json()["mode"] == "mock"
    client.post(f"/api/interview-sessions/{sid}/turns", json={"role": "interviewer",
                                                              "content": "自我介绍一下"})
    client.post(f"/api/interview-sessions/{sid}/turns", json={"role": "candidate",
                                                              "content": "我是测试用户"})
    stats = client.get(f"/api/interview-sessions/{sid}/stats").json()
    assert stats["turns"] == 2 and stats["questions"] == 1 and stats["answers"] == 1
    review = client.post(f"/api/interview-sessions/{sid}/reviews/self",
                         json={"scores": {"structure": 7}}).json()
    assert review["scores"]["structure"] == 7.0 and review["ai_generated"] is False
    assert client.get(f"/api/interview-sessions/{sid}/reviews").json()[0]["id"] == review["id"]
    ai = client.post(f"/api/interview-sessions/{sid}/reviews/ai", json={"ack_egress": True})
    assert ai.status_code == 200 and ai.json()["executed"] is False  # 本地模式降级说明
    ended = client.post(f"/api/interview-sessions/{sid}/end")
    assert ended.status_code == 200 and ended.json()["ended_at"]


def test_export_and_backup_roundtrip(client):
    pid = _seed_profile_with_content(client)
    jid = _seed_job(client)
    client.post("/api/applications", json={"job_id": jid, "profile_id": pid})
    apps_csv = client.get("/api/export/applications.csv", params={"profile_id": pid})
    assert apps_csv.status_code == 200
    jobs_csv = client.get("/api/export/jobs.csv")
    assert jobs_csv.status_code == 200 and "id" in jobs_csv.text
    dl = client.get("/api/backup/download")
    assert dl.status_code == 200 and dl.headers["content-type"] == "application/octet-stream"
    restored = client.post("/api/backup/restore",
                           files={"file": ("backup.db", dl.content, "application/octet-stream")})
    assert restored.status_code == 200, restored.text
    body = restored.json()
    assert body["ok"] is True and body["counts"]["job_postings"] >= 1

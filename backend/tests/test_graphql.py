"""GraphQL API (/api/graphql): nested reads in one request, effective terms after amendments, batching, query limits, read-only, and the same access
rules as REST (sign-in, and a property-limited account sees its property only)."""
import pytest
from sqlalchemy import event

from tests import test_property_manager as pm

HARBOR = pm.HARBOR
hotels, manager = pm.hotels, pm.manager      # fixtures reused: two properties and an account limited to the Harbor one


def gql(client, query, headers=None, **variables):
    r = client.post("/api/graphql", json={"query": query, "variables": variables}, headers=headers or {})
    return r.status_code, r.json()


def test_a_contract_and_everything_linked_to_it_in_one_request(client):
    code, body = gql(client, """
      { contracts(search: "Master Services Agreement – Accentia", type: "MSA") {
          id title paymentTermsDays
          effectiveTerms { term value fromAmendment sourceContract { type title } }
          children(type: "Amendment") { title overrides }
          clauses { type page }
          fields { field value confidence page }
          renewal { noticeDeadline bucket }
      } }""")
    assert code == 200 and "errors" not in body, body
    [msa] = body["data"]["contracts"]
    assert msa["paymentTermsDays"] == 45                                   # the original says 45 days
    pay = next(t for t in msa["effectiveTerms"] if t["term"] == "payment_terms_days")
    assert pay["value"] == "30" and pay["fromAmendment"] and pay["sourceContract"]["type"] == "Amendment"     # the amendment changed it to 30
    assert msa["children"] and "payment_terms_days" in msa["children"][0]["overrides"]
    assert msa["clauses"] and all(c["page"] for c in msa["clauses"])
    assert {f["field"] for f in msa["fields"]} >= {"effective_date", "expiry_date"}
    assert msa["renewal"]["noticeDeadline"]


def test_related_rows_are_loaded_in_batches_not_per_contract(client):
    from app.db import engine

    q = "{ contracts(limit: 30) { id clauses { type } fields { field sourceClause { page } } obligations { title } checks { rule } renewal { bucket } } }"
    counts = []
    for limit in (3, 30):
        n = [0]
        listener = lambda *a, **k: n.__setitem__(0, n[0] + 1)          # noqa: E731
        event.listen(engine, "before_cursor_execute", listener)
        try:
            code, body = gql(client, q.replace("limit: 30", f"limit: {limit}"))
        finally:
            event.remove(engine, "before_cursor_execute", listener)
        assert code == 200 and "errors" not in body and len(body["data"]["contracts"]) >= min(limit, 3)
        counts.append(n[0])
    assert counts[1] <= counts[0] + 2, counts                             # ten times the contracts, about the same number of queries


def test_queries_that_are_too_deep_or_too_large_are_refused(client):
    deep = "{ contracts { " + "parent { " * 8 + "id" + " }" * 8 + " } }"
    _, body = gql(client, deep)
    assert body.get("errors") and "depth" in body["errors"][0]["message"]
    _, body = gql(client, "{ contracts(limit: 100000) { id } }")
    assert len(body["data"]["contracts"]) <= 200


def test_only_the_listed_mutations_exist(client):
    _, body = gql(client, 'mutation { deleteContract(id: 1) }')
    assert body.get("errors")                                              # nothing can be deleted through GraphQL


def test_the_endpoint_serves_graphiql_for_a_browser(client):
    assert client.get("/api/graphql", headers={"accept": "text/html"}).status_code == 200


def test_sign_in_is_required_when_auth_is_on(manager):
    c, adm, gm, ids = manager
    code, _ = gql(c, "{ contracts { id } }")
    assert code == 401
    code, body = gql(c, "{ contracts(limit: 200) { id } }", headers=adm)
    assert code == 200 and len(body["data"]["contracts"]) > 3


def test_a_property_limited_account_sees_its_property_only(manager):
    c, adm, gm, ids = manager
    code, body = gql(c, "{ contracts(limit: 200) { id } properties { name } vendors { name } }", headers=gm)
    assert code == 200, body
    seen = {r["id"] for r in body["data"]["contracts"]}
    assert ids["harbor"] in seen and ids["msa"] in seen                  # its schedule, and the group agreement it hangs off
    assert ids["lodge"] not in seen and ids["other"] not in seen          # never another property's
    assert [p["name"] for p in body["data"]["properties"]] == [HARBOR]
    assert "PM Linen Inc" not in {v["name"] for v in body["data"]["vendors"]}
    _, body = gql(c, "query($id: Int!) { contract(id: $id) { id } }", headers=gm, id=ids["lodge"])
    assert body["data"]["contract"] is None                               # asking by id does not get round it
    _, body = gql(c, "query($id: Int!) { contract(id: $id) { children { id property } } }", headers=gm, id=ids["msa"])
    assert {ch["id"] for ch in body["data"]["contract"]["children"]} == {ids["harbor"]}        # the agreement's other schedule stays hidden
    _, body = gql(c, '{ contracts(property: "PM Lodge") { id } }', headers=gm)
    assert body["data"]["contracts"] == []


@pytest.mark.parametrize("field", ["renewals { contractId }", "obligations { contractId }", "invoices { contractId }"])
def test_portfolio_lists_are_narrowed_for_a_property_limited_account(manager, field):
    c, adm, gm, ids = manager
    _, everything = gql(c, "{ " + field + " }", headers=adm)
    _, mine = gql(c, "{ " + field + " }", headers=gm)
    key = field.split()[0]
    allowed = set(_allowed_ids())
    assert all(r["contractId"] in allowed for r in mine["data"][key] if r["contractId"] is not None)
    assert len(mine["data"][key]) <= len(everything["data"][key])


def _allowed_ids():
    from app import scope
    from app.db import SessionLocal

    with SessionLocal() as s:
        return scope.contract_ids(s, HARBOR)


# ------------------------------------------------------------------ mutations
@pytest.fixture()
def scratch_contract(seeded):
    """A throwaway contract to correct (with a source path, as corrections are kept per file); removed afterwards."""
    from sqlalchemy import text as t

    from app.db import SessionLocal

    with SessionLocal() as s:
        cid = s.execute(t("INSERT INTO contracts (title, vendor, type, status, annual_value, source_path) VALUES "
                          "('GQL scratch MSA', 'GQL Test Inc', 'MSA', 'active', 1000, 'test/gql_scratch.md') RETURNING id")).scalar()
        s.commit()
    yield cid
    with SessionLocal() as s:
        s.execute(t("DELETE FROM field_corrections WHERE source_path = 'test/gql_scratch.md'"))
        s.execute(t("DELETE FROM renewal_decisions WHERE contract_id = :c"), {"c": cid})
        s.execute(t("DELETE FROM contracts WHERE id = :c"), {"c": cid})
        s.commit()


CORRECT = "mutation($id: Int!, $v: String) { correctField(contractId: $id, field: \"annual_value\", value: $v, note: \"from the signed copy\") " \
          "{ field value original contract { annualValue fields { field value confidence } } } }"


def test_correct_field_changes_the_value_and_keeps_the_original(client, scratch_contract):
    _, body = gql(client, CORRECT, id=scratch_contract, v="2500")
    assert "errors" not in body, body
    r = body["data"]["correctField"]
    assert r["value"] == "2500.0" and r["contract"]["annualValue"] == 2500.0
    assert {"field": "annual_value", "value": "2500.0", "confidence": 1.0} in r["contract"]["fields"]
    _, body = gql(client, CORRECT, id=scratch_contract, v="not a number")
    assert body["errors"][0]["message"].startswith("not a valid value") and body["errors"][0]["extensions"]["code"] == 422


def test_record_renewal_decision_and_update_obligation(client, scratch_contract):
    m = "mutation($id: Int!, $d: String!) { recordRenewalDecision(contractId: $id, decision: $d, note: \"retender\") { id decision contract { title } } }"
    _, body = gql(client, m, id=scratch_contract, d="renegotiate")
    assert body["data"]["recordRenewalDecision"]["decision"] == "renegotiate"
    assert body["data"]["recordRenewalDecision"]["contract"]["title"] == "GQL scratch MSA"
    _, body = gql(client, m, id=scratch_contract, d="shrug")
    assert "decision must be" in body["errors"][0]["message"]

    from sqlalchemy import text as t

    from app.db import SessionLocal

    with SessionLocal() as s:
        oid, before = s.execute(t("SELECT id, status FROM obligations ORDER BY id LIMIT 1")).one()
    try:
        _, body = gql(client, "mutation($id: Int!) { updateObligation(id: $id, status: \"done\") { id status contract { id } } }", id=oid)
        assert body["data"]["updateObligation"]["status"] == "done"
        _, body = gql(client, "mutation($id: Int!) { updateObligation(id: $id, status: \"maybe\") { id } }", id=oid)
        assert "status must be" in body["errors"][0]["message"]
    finally:
        gql(client, "mutation($id: Int!, $s: String!) { updateObligation(id: $id, status: $s) { id } }", id=oid, s=before)


def test_admin_mutations_validate_and_start_runs(client, monkeypatch):
    _, body = gql(client, 'mutation { addDocuments(files: [{filename: "virus.exe", contentBase64: "AAAA"}]) { saved } }')
    assert "can be read" in body["errors"][0]["message"] and body["errors"][0]["extensions"]["code"] == 400
    monkeypatch.setattr("app.routes_admin.start_pipeline_run", lambda: {"started": True})
    _, body = gql(client, "mutation { runPipeline { started message } }")
    assert body["data"]["runPipeline"] == {"started": True, "message": None}


def test_mutations_need_the_same_role_and_property_as_rest(manager, scratch_contract):
    c, adm, gm, ids = manager
    assert c.post("/api/graphql", json={"query": "mutation { runPipeline { started } }"}).status_code == 401      # signed out: refused at the door
    assert c.post("/api/users", headers=adm, json={"email": "view@hotel.test", "password": "password-1", "role": "viewer"}).status_code == 200
    viewer = pm.H(c.post("/api/auth/login", json={"email": "view@hotel.test", "password": "password-1"}).json()["token"])

    _, body = gql(c, CORRECT, headers=viewer, id=scratch_contract, v="1")
    assert body["errors"][0]["message"] == "This needs the reviewer role"
    _, body = gql(c, CORRECT, headers=gm, id=scratch_contract, v="1")
    assert "limited to" in body["errors"][0]["message"]                    # a property manager cannot correct fields (nor through REST)
    _, body = gql(c, "mutation { runPipeline { started } }", headers=gm)
    assert body["errors"][0]["message"] == "This needs the admin role"

    decide = "mutation($id: Int!) { recordRenewalDecision(contractId: $id, decision: \"exit\") { decision } }"
    _, body = gql(c, decide, headers=gm, id=ids["lodge"])
    assert "limited to" in body["errors"][0]["message"]                    # another property's contract
    _, body = gql(c, decide, headers=gm, id=ids["harbor"])
    assert body["data"]["recordRenewalDecision"]["decision"] == "exit"      # its own property's contract

    _, body = gql(c, CORRECT, headers=adm, id=scratch_contract, v="3000")
    assert body["data"]["correctField"]["value"] == "3000.0"

    from sqlalchemy import text as t

    from app.db import SessionLocal

    with SessionLocal() as s:
        log = s.execute(t("SELECT path, status, event FROM audit_log WHERE path LIKE '/api/graphql%' ORDER BY id")).all()
        s.execute(t("DELETE FROM renewal_decisions WHERE contract_id = :c"), {"c": ids["harbor"]})
        s.commit()
    assert ("/api/graphql mutation correctField", 403, "denied") in log and ("/api/graphql mutation correctField", 200, "request") in log
    assert ("/api/graphql mutation recordRenewalDecision", 200, "request") in log
    n = len(log)
    gql(c, "{ contracts(limit: 3) { id } }", headers=adm)                 # reads are not changes: not written to the audit log
    with SessionLocal() as s:
        assert s.execute(t("SELECT count(*) FROM audit_log WHERE path LIKE '/api/graphql%'")).scalar() == n

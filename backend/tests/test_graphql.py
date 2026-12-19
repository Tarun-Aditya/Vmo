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


def test_it_is_read_only(client):
    _, body = gql(client, 'mutation { deleteContract(id: 1) }')
    assert body.get("errors")                                              # the schema has no mutations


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

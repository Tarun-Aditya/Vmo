# GraphQL API

`/api/graphql` is a GraphQL endpoint over the same data and the same changes as the REST API. It sits beside the REST API, not in
place of it: the screens, connectors, e-signature callbacks and tests keep using REST. Code: `backend/app/graphql_api.py`.
The full schema is in `docs/reference/SCHEMA.graphql` (generated).

## Who uses it

Today: other systems, reports, scripts, and people in GraphiQL. **The frontend still uses REST** for every screen (through
`api()` in `frontend/src/lib.ts`). Both go through the same backend, middleware and database, so a change made through
one is visible through the other at once.

**Next task:** move the frontend's data-heavy screens to GraphQL, starting where one query replaces several REST calls:
contract detail (the contract, fields, clauses, linked documents, effective terms), then Properties and My hotel (each
hotel with its contracts and obligations). They will POST to `/api/graphql` through the existing `api()` helper, with no
new library. REST stays for uploads, streaming (Ask), the editor's live channel, connectors, e-signature callbacks and
anything not moved.

## Why it is here

With REST, a client that wants a contract, its schedules, their obligations, the values extracted with their source
clauses and its current terms after amendments makes one call per resource and gets every field of each. With GraphQL it
asks once, for exactly the fields it needs:

```graphql
{
  contract(id: 17) {                       # any contract id
    title
    paymentTermsDays                       # what the document itself says
    effectiveTerms {                       # what applies today, after amendments
      term value fromAmendment
      sourceContract { title type }
    }
    renewal { noticeDeadline daysLeft bucket }
    children(type: "SOW") {
      title property annualValue
      obligations { title dueDate status }
    }
    fields { field value confidence page sourceClause { type page text } }
    checks(result: "fail") { rule severity actual expected }
  }
}
```

## Using it

- **In a browser:** open `http://localhost:8000/api/graphql` for GraphiQL, an editor with the schema, autocompletion and
  documentation for every type and field.
- **From code:** `POST /api/graphql` with `{"query": "...", "variables": {...}}`:

```bash
curl -s localhost:8000/api/graphql -H 'content-type: application/json' \
  -d '{"query": "{ renewals(bucket: \"overdue\") { noticeDeadline contract { title vendor } } }"}'
```

With `AUTH_MODE=on`, send the same token as for REST: `Authorization: Bearer <token>`.

## What you can ask for

| Entry point | Returns | Arguments |
|---|---|---|
| `contracts` | documents, newest effective date first | `vendor`, `type`, `property`, `status`, `search` (title or vendor), `limit`, `offset` |
| `contract(id)` | one document | |
| `renewals` | last days to act, soonest first | `bucket` (overdue, 30, 60, 90, later), `autoRenewOnly`, `limit` |
| `obligations` | duties across contracts, earliest due first | `status`, `kind`, `dueWithinDays`, `limit` |
| `properties` | hotels or sites, each with the contracts that apply there and their share | |
| `vendors` | vendors, each with contracts and risk scorecard | `search`, `limit` |
| `alerts` | raised alerts, newest first | `status`, `severity`, `limit` |
| `invoices` | invoices, newest first | `vendor`, `contractId`, `limit` |

From a `Contract` you can reach: `parent`, `children(type)`, `clauses(type)`, `fields` (each with `sourceClause`), `values`
(configured values and limits), `checks(result)`, `obligations`, `effectiveTerms` (each with `sourceContract`), `renewal`
and `invoices`. From a `Renewal` or `Obligation`, its `contract`.

## Changing data: mutations

| Mutation | What it does | Who may | Same as |
|---|---|---|---|
| `correctField(contractId, field, value, note)` | Correct an extracted field; it sticks when the document is read again, and the first extracted value is kept as `original` | reviewer | `PUT /api/contracts/{id}/fields/{field}` |
| `recordRenewalDecision(contractId, decision, owner, note)` | Record renew, renegotiate, exit or extend (history kept) | reviewer; a property manager for its property | `POST /api/renewals/decisions` |
| `updateObligation(id, status, note, completedOn)` | Mark an obligation open, done or waived | reviewer; a property manager for its property | `PATCH /api/obligations/{id}` |
| `addDocuments(files, category, owner, status)` | Save files (name and base64 bytes) into the inbox; the pipeline reads them as soon as it is free, skipping identical files | admin | `POST /api/admin/pipeline/files` |
| `runPipeline` | Start a run of every pipeline now | admin | `POST /api/admin/pipeline/run` |

```graphql
mutation {
  recordRenewalDecision(contractId: 17, decision: "exit", note: "Retender before the next window") {   # any contract id
    id decision
    contract { title renewal { noticeDeadline } }
  }
}
```

Each mutation calls the same function as its REST endpoint, so validation, messages and side effects are identical. An
error comes back in `errors`, with the REST status in `extensions.code` (400, 401, 403, 404, 413, 422). `correctField`
values are written as text and converted by field type (`"2500"`, `"2027-03-31"`, `"true"`). Field names for
`correctField` are the database names (`annual_value`, `payment_terms_days`, ...).

Field names are camelCase versions of the database columns (`payment_terms_days` → `paymentTermsDays`). `effectiveTerms`
uses the database names in `term` (`payment_terms_days`) so they match the REST API and `v_effective_terms`.

## Rules

- **Access, as for REST.** With `AUTH_MODE=on` any signed-in viewer can query, and each mutation needs the role shown
  above. With sign-in off, as for REST, everything is open. A property-limited account (a property
  manager) is narrowed to its property in every resolver: the same contracts `app/scope.py` allows for REST, and
  everything reached from them. Asking for another property, or for a contract outside it by id, returns nothing; a
  change to another property's contract is refused.
- **Audit.** Every mutation, allowed or refused, is written to the audit log as `/api/graphql mutation <name>`. Reads are
  not changes and are not logged.
- **Size limits.** A query deeper than 8 levels, longer than 2,000 tokens or with more than 15 aliases is refused before
  it runs. Every list returns at most 200 items (`limit` above 200 is cut to 200; default 50).
- **Speed.** Related rows are loaded for every contract in the response at once, one query per relation, not one per
  contract: in the tests, ten times the contracts cost about the same number of database queries.

## Extending it

- A new field on an existing type: add it to the `strawberry.type` class and select it in the SQL that builds the type.
- A new relation from `Contract`: add a method that calls `ctx.batch(name, sql, self.id)`, where the SQL selects rows
  with a `contract_id` column filtered by `contract_id = ANY(:ids)`. That keeps it batched.
- A new list: filter by `ctx.allowed()` (`_ids_clause`) so property-limited accounts stay narrowed.
- A new mutation: put the change in one function used by the REST endpoint and the mutation, then in the mutation call
  `_require(info, name, role, property_ok)`, `_own(...)` for a property manager's own records, and `_run(...)`, which
  turns HTTP errors into GraphQL errors and writes the audit entry.
- Add a test to `backend/tests/test_graphql.py`, then regenerate the references (`make reference-docs`).

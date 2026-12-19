# GraphQL API

`/api/graphql` is a read-only GraphQL endpoint over the same data the REST API serves. It sits beside the REST API, not in
place of it: the screens, connectors, e-signature callbacks and tests keep using REST. Code: `backend/app/graphql_api.py`.
The full schema is in `docs/reference/SCHEMA.graphql` (generated).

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

Field names are camelCase versions of the database columns (`payment_terms_days` → `paymentTermsDays`). `effectiveTerms`
uses the database names in `term` (`payment_terms_days`) so they match the REST API and `v_effective_terms`.

## Rules

- **Read-only.** There are no mutations yet; changes go through the REST API.
- **Access, as for REST.** With `AUTH_MODE=on` any signed-in viewer can query. A property-limited account (a property
  manager) is narrowed to its property in every resolver: the same contracts `app/scope.py` allows for REST, and
  everything reached from them. Asking for another property, or for a contract outside it by id, returns nothing.
- **Size limits.** A query deeper than 8 levels, longer than 2,000 tokens or with more than 15 aliases is refused before
  it runs. Every list returns at most 200 items (`limit` above 200 is cut to 200; default 50).
- **Speed.** Related rows are loaded for every contract in the response at once, one query per relation, not one per
  contract: in the tests, ten times the contracts cost about the same number of database queries.

## Extending it

- A new field on an existing type: add it to the `strawberry.type` class and select it in the SQL that builds the type.
- A new relation from `Contract`: add a method that calls `ctx.batch(name, sql, self.id)`, where the SQL selects rows
  with a `contract_id` column filtered by `contract_id = ANY(:ids)`. That keeps it batched.
- A new list: filter by `ctx.allowed()` (`_ids_clause`) so property-limited accounts stay narrowed.
- Add a test to `backend/tests/test_graphql.py`, then regenerate the references (`make reference-docs`).

## Next

Mutations (correct an extracted value, record a renewal decision, add a document, run the pipeline), calling the same
service functions as the REST endpoints and requiring the reviewer role, are the next step after review.

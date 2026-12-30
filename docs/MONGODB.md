# MongoDB as a source

The gateway reads MongoDB 6.0 or later, standalone or replica set. Qlar writes an aggregation pipeline as JSON; the
gateway checks it, runs it, and sends back rows.

## 1. A read-only account

```javascript
use admin
db.createUser({
  user: "qlar_reader", pwd: "...",
  roles: [{ role: "read", db: "sales" }, { role: "read", db: "catalog" }]
})
```

Give it `read` and nothing more. MongoDB has no read-only transaction, so this role is the guarantee that does not
depend on our code.

## 2. Settings

| Setting | Meaning |
|---|---|
| `DB_PROVIDER=mongodb` | |
| `DB_HOST`, `DB_PORT` | One server, or several `host:port` separated by commas for a replica set |
| `DB_NAME` | One or more databases, separated by commas |
| `DB_USER`, `DB_PASSWORD` | The account above; the password can live in a keystore as for any other source |
| `TABLE_ALLOWLIST` | Optional: only these collections, written as `database.collection` |
| `MONGODB_DENIED_FIELDS_FILE` | Optional: fields nobody may read (below) |
| `DB_OPT_<NAME>` | Any PyMongo option: `DB_OPT_REPLICASET`, `DB_OPT_TLS`, `DB_OPT_AUTHSOURCE`, `DB_OPT_READPREFERENCE` |
| `DB_OPT_SRV=true` | `DB_HOST` is a `mongodb+srv` name (Atlas) |

## 3. Fields nobody may read

```json
{
  "sales.customers": ["name", "national_id", "contact.phone"],
  "sales.orders": ["customer_name"]
}
```

A listed field is removed at every place a query opens the collection, before anything else happens, so it cannot be
returned, filtered on, or reached through a join. It is not part of the schema Qlar receives either. The list lives
here and Qlar cannot change it. A file that is named but missing or malformed stops the gateway.

## What Qlar learns about the schema

MongoDB keeps no schema, so the gateway samples up to 1,000 documents per collection and sends field names, types and
how often each is filled. For a text field with at most 12 distinct, repeating, short values it also sends those values
(`OPEN|CLOSED`), because a filter needs them. Relations are guessed from names such as `customerId` and checked against
the data; only the percentage of matches is sent. Documents never are.

If the values of a field must not leave either, put the field on the denied list.

## What a query may do

Stages: `$match $project $addFields $set $unset $group $sort $limit $skip $unwind $lookup $unionWith $count $facet
$bucket $bucketAuto $sortByCount $replaceRoot $replaceWith $setWindowFields`. Anything else is refused, and so are
`$function`, `$accumulator` and `$where`: they run JavaScript on your server, which the `read` role does not prevent.

`$lookup` to another configured database is answered by the gateway, up to 20,000 documents or 12 MB on each side.

## Kubernetes

As in [INSTALL.md](INSTALL.md), with the denied list in a `ConfigMap` mounted as a file. Run the gateway in the same
cluster: members of a replica set announce their in-cluster names, which nothing outside can resolve.

## The statement format

`execute_query`: `{"collection": "db.name", "pipeline": [...], "filters": {...}}`. Literals are Extended JSON.
`filters` is Qlar's row-level security: when present, every collection a pipeline reads must be listed, with
`{"match": {...}}`, `{"via": {"collection", "localField", "foreignField", "match"}}`, a list of those that must all hold,
or `null` for no restriction.

`introspect`: `{"op": "collections"}`, `{"op": "fields", "collections": [...], "sample": 1000}` or
`{"op": "relations"}`.

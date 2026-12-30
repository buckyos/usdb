# USDB Change Fragments

Every operator-visible or protocol-visible change must add one immutable JSON
fragment under `.release-notes/fragments/`. The same path is used in the USDB,
go-ethereum, and SourceDAO repositories. The cross-repository release workflow
reads fragments from the exact revisions frozen by the release manifest.

Use a globally unique, lowercase kebab-case `change_id`; the file name must be
`<change_id>.json`. A change spanning repositories should have one owning
fragment with all affected scopes instead of duplicate fragments in each
repository.

```json
{
  "schema_version": "usdb-change-fragment:v1",
  "change_id": "example-change",
  "type": "changed",
  "scopes": ["deployment", "node-runtime"],
  "summary": "Describe the result in one line",
  "details": [
    "Describe observable behavior and important implementation boundaries.",
    "Describe failure, recovery, or review consequences when relevant."
  ],
  "operator_actions": [
    "Run the explicit operator action before restarting the node."
  ],
  "compatibility": {
    "network_reset": false,
    "data_rebuild": false,
    "config_change": true,
    "restart_required": true
  },
  "references": [
    "https://github.com/buckyos/usdb/issues/1"
  ]
}
```

Allowed `type` values are `added`, `changed`, `deprecated`, `fixed`,
`internal`, `removed`, and `security`. Allowed scopes are defined by
`docker/scripts/tools/release_notes.py`; extend that reviewed list before using
a new scope.

Compatibility fields have operational meanings:

- `network_reset`: existing nodes cannot remain on the same network identity;
- `data_rebuild`: the network remains the same, but derived/local data must be rebuilt;
- `config_change`: an operator-owned setting must change;
- `restart_required`: the installed runtime must be replaced or restarted.

Set only the strongest required data action: `network_reset=true` makes
`data_rebuild=true` redundant. `operator_actions` may be empty when the release
requires no release-specific manual action.

Fragments are append-only after publication. Never edit or delete a fragment
already included in a GitHub Release. The generator rejects such mutations
between release revisions.

Commit bodies may include one or more trailers when one commit has multiple
independently reviewable release effects:

```text
Release-Note: example-change
Release-Note: another-change
```

Each change ID may appear only once in a commit. Do not combine
`Release-Note: none` with a change ID. Use `Release-Note: none` by itself for
maintenance commits that intentionally have no release-note entry. Schema v2
stores the complete ordered trailer list and reports a commit as classified
only when every referenced fragment exists in the release range. Missing or
unknown trailers remain `unclassified` in `release-changes.json` but do not
block Candidate generation. Reviewers must inspect the unclassified list; a
later schema may make full coverage mandatory.

Validate current fragments locally with:

```bash
python3 docker/scripts/tools/release_notes.py validate-fragments \
  --repository-root .
```

USDB Fast reports coverage for each PR and push to master. A single push may
omit a fragment added earlier in the release or owned by another repository.
Before tagging, run the full review from the USDB checkout with all three
sibling repositories present. Replace the example with the last **published**
release for the same network generation. An unused or failed tag is not a
release boundary.

```bash
python3 docker/scripts/tools/release_notes.py audit-fragments \
  --since-release usdb-testnet-v1-r28
```

The review reads committed changes through each local HEAD. It checks the
previous USDB and Go tags against the tagged lock, which also identifies the
previous SourceDAO revision. It does not fetch, edit commits or check GitHub
publication status. Missing trailers and unmatched IDs are advisory. A bad
range, invalid fragment or duplicate ID fails the local audit.

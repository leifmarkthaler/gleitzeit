# Roadmap

Where Gleitzeit is going - the direction, not a promise: priorities change
with what users need. What is released is in [CHANGELOG.md](CHANGELOG.md);
design records of built features are in [docs/decisions/](docs/decisions/).

## Now: 0.5.4

- **Comparing two runs** - task by task, live or archived: what differs, why,
  where it started (`gleitzeit diff`, the UI's Compare tab).
- **Replay that runs again only what receives a different input** - reuse
  decided by each task's recorded input; replay from any version of a run's
  history; `replay: always` for steps that depend on the outside world.
- **Archiving on demand** and a bounded Redis: what archived runs keep in
  Redis has a lifetime.

## Next

- **Export a run as W3C PROV and Workflow Run RO-Crate** - standard
  provenance, reconstructed from Gleitzeit's own records; privacy-aware
  export profiles (structure only by default); a run with its files as one
  package for repositories and publications.
- **0.6.0 - the first Beta**: users and groups with checked identities -
  who submitted, added tasks, replayed, approved - recorded in the history
  and the report; permissions per group and namespace; agents with their own
  identity and limits.
- **Workflows that are easier to write** - less to learn for the common cases.

## Later

- **Chaining workflows** - one run's result as the next run's input, with
  lineage both ways and replay across the chain.
- **Budgets for agents and runs** - tokens and cost, besides round limits.
- **Composite tools for agents** - a tool that is a small recorded workflow
  (retried, replayable, with files) instead of one function.
- **Routing tasks by type** - workers that take only some task types.
- **Browsing the archive**, more join rules (a consensus join), several tool
  calls per agent round.

Suggestions and use cases are welcome as issues.

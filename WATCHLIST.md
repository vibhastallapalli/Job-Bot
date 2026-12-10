# Watchlist and discovery settings

Exa discovery runs weekly by default with 16 public-job search queries. Set `discovery.exa_queries` to override them and `EXA_API_KEY` to use an authenticated MCP session. `BRAVE_API_KEY` enables Brave search. An explicit `discovery.sources` list controls whether Exa runs.

To load an employer-board export, add its path to `discovery.import_files` in your local configuration. For the existing nana-jobs checkout, the discovery settings are:

```json
{
  "sources": ["exa", "freehire", "db", "import"],
  "import_files": ["C:/path/to/nana-jobs/config/employer-boards.json"]
}
```

Imports are added as unverified in one batch. The `discovery.max_new_boards` limit applies to boards found through search and observed URLs. Each watchlist run attempts up to `max_boards_per_run` boards, oldest fetch first. At the default of 120 boards every six hours, a 900-board rotation takes eight runs. Change the cap in your local watchlist if needed.

A board with a missing posting endpoint can become inactive. The Sources panel shows host-level pauses and lets you clear them after a verification block or rate limit.

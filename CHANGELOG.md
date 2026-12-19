# Changelog

## v0.1.0 — Initial release (planned)

- Authorized local export through classic QQ 9.7.25 desktop UI.
- Numeric group-ID verification, scrolling and category traversal.
- Local authenticated FastAPI service with asynchronous serial jobs.
- Native TXT parsing, JSON queries, inclusive time filtering and pagination.
- Synthetic offline test fixtures and Windows startup scripts.
- Chinese and English project documentation.
- Hardened failure handling: task-owned staging files with a no-clobber commit preserve pre-existing output files.
- Serial worker isolates filesystem and exporter faults per task and recovers when the data directory becomes available.
- Placeholder API tokens are rejected; identity-failure diagnostics keep only counts and lengths, and HTTP access logging is off by default.

### Known limitations

- Current scope is the tested classic QQ version and local desktop environment.
- Message history depends on the native client export; media and deleted records are not restored.
- Task history and latest-export indices are in memory.

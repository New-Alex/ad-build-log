# Repeat client observations

Run `ad-build-log client-cases` to list public reports, then `ad-build-log client-cases record.json` to analyze an observation. Paste the same JSON in Investigate to save it. Exit 0 means a valid analysis. These are reported observations, never acceptance decisions. Remove private event details before import. No commands in the record execute.

```json
{"client_case":"gemini-start","before":{"version":"0.32.1","branch":"npm","environment":"Windows x64 Node 24.13.0 host","method":"node --no-warnings=DEP0040 <gemini-cli>/dist/index.js --version, no relaunch, stdin closed","input":"--version","origin":"local","events":[{"kind":"version","output":"0.32.1","ms":22708}]}}
```

To repeat after an update add an after object with the same fields. Preserve the fixture ID or input digest, environment and method. Record the actual version and branch. Use local, simulation or reported for origin. Comparable runs may show a new signal, no longer reproduced, unchanged or unstable. A single observation cannot prove a fix. For the other four cases use the event formats from [Investigate](investigate.md). Each record covers one scenario. For an exit-code pair keep the environment names identical to the outer environment. A missing final event requires an explicit timeout.

## Local checks and limits

- [Gemini CLI startup](https://github.com/google-gemini/gemini-cli/issues/21623). The narrow check measures only time to version output. With GEMINI_CLI_NO_RELAUNCH=true, GEMINI_TELEMETRY_ENABLED=false and NO_COLOR=1 the example above exceeded the 20 s threshold. Two runs in a restricted environment reached the 35 s timeout. These runs do not establish a cause. A Windows user on the same thread reported improvement to 0.74 s with 0.36.0. This is external evidence under different conditions. No local upgrade was tested.
- [Codex npm startup](https://github.com/openai/codex/issues/62123). On this Windows npm installation codex.cmd --version returned codex-cli 0.163.0. The missing dependency reported on 0.169.1 did not reproduce on this earlier build. This does not test the affected release.
- For a known corrected local control see the booking demo. Replaying synthetic records tests the detector only. No conversation, model or account is needed.

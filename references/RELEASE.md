# Release verification

Run from the skill repository in a development Python environment. Build tooling is not needed to use the skill. Start with an empty artifact directory so the verifier checks the intended wheel and source distribution.

```bash
python -B -m unittest discover -s tests
python -m pip install build
python -m build --outdir dist/release
python -B tests/release_smoke.py dist/release
```

The source distribution contains `SKILL.md`, the standalone script and its libraries, and all command references. The wheel provides the `easy-datacheck` command. The smoke test stages the skill in a directory named `easy-datacheck`, runs both entry points from an unrelated working directory, installs the wheel without contacting a package index, checks package/CLI version agreement, and validates distinct literal identifiers with a minimal JSON response.

Release checklist:

1. Review `CHANGELOG.md`, the project version, and `git diff --check`.
2. Require a green `push` CI run on the exact release revision: Ubuntu, Windows and macOS on both supported matrix versions, plus the optional DuckDB/Parquet integration job. To validate before merging, use a `release-validation/<version>` branch and match the run's head SHA to the candidate. Do not substitute a pull request merge run or an older `main` run.
3. Download the `release-distributions` artifact from that green run into an empty directory, then run the smoke test again on the downloaded bytes:

   ```bash
   gh run download <run-id> --name release-distributions --dir dist/verified
   python -B tests/release_smoke.py dist/verified
   ```

4. Do not tag or publish until checks are green and publication is approved. Use the verified files from the exact tagged revision, with a `SHA256SUMS.txt` manifest. After publication, download using the README command, verify both checksums, and smoke-test the published files.

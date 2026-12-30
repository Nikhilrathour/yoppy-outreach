# Contributing

Start with the local setup in [README.md](README.md). Use a fresh database and fictional contacts. Leave workers off and avoid real provider credentials while testing.

1. Create a branch for one change. Include a regression test for fixes.
2. Run the following checks in your activated virtual environment.

   ```sh
   python -m pip check
   python -m unittest discover -s tests -v
   git diff --check
   ```

3. Stage individual files and review `git diff --cached`. Exclude local settings, database files, provider credentials, contact exports, screenshots with private data and deployment scripts.
4. Describe the behavior change, reproduction steps and tests in your pull request. Document new configuration in both `.env.example` and the README.

CI runs the tests on Linux with Python 3.11 through 3.13. For security reports, use [the private disclosure process](SECURITY.md).

To package a reviewed revision, use `git archive --format=zip --prefix=yoppy-outreach/ -o yoppy-outreach.zip HEAD`. Distribute the resulting archive only after checking its contents. Never zip an entire working directory that contains live data.

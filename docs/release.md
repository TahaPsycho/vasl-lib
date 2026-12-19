# Release checklist

Use this checklist for every public release. Replace `X.Y.Z` with the new
version (for example `0.3.0`).

## 1. Prepare the version

- [ ] Update `version` in `pyproject.toml`.
- [ ] Update `__version__` in `vasl/config.py` (it must match the tag).
- [ ] Add a dated `## [X.Y.Z]` section to `CHANGELOG.md` and the compare link
      at the bottom.
- [ ] Update test counts or version badges in `README.md` and `README.en.md`
      if they changed.

## 2. Check locally

```bash
python -m pip install -e ".[dev]"
python -m pytest
python -m ruff check vasl tests
python -m ruff format --check vasl tests
python scripts/check_version.py vX.Y.Z
python -m pip install -r requirements-docs.txt
python -m mkdocs build --strict
```

- [ ] All tests pass (live tests stay skipped without credentials).
- [ ] Lint, format check, version check and docs build pass.

## 3. Commit and tag

```bash
git add -A
git commit -m "Release vX.Y.Z"
git push origin main
git tag -a vX.Y.Z -m "Release vX.Y.Z"
git push origin vX.Y.Z
```

- [ ] Working tree is clean and the tag matches `X.Y.Z`.

## 4. Configure the PyPI token secret

The publish workflow authenticates with a PyPI API token, stored as a GitHub
secret (no Trusted Publisher is needed):

- [ ] On PyPI: **Account settings → API tokens → Add API token**. Scope it to
      the project `vasl-lib` (or use an account token for the first upload).
- [ ] In GitHub: **Settings → Secrets and variables → Actions → New repository
      secret**. Name it `PYPI_API_TOKEN` and paste the token.
- [ ] Optional: **Settings → Environments** → create the `pypi` environment.
      If you use it, add the secret there or keep it at repository level.

The token starts with `pypi-`. Never commit it or paste it into an issue.

## 5. Enable GitHub Pages

- [ ] In GitHub: **Settings → Pages** → **Build and deployment** →
      **Source: GitHub Actions**.
- [ ] Push to `main` (or run the **Docs** workflow) and check that
      <https://tahapsycho.github.io/vasl-lib/> is live.

## 6. Create the GitHub release

- [ ] **Releases → Draft a new release** → choose tag `vX.Y.Z`.
- [ ] Title `vX.Y.Z`; paste the `CHANGELOG.md` section as the notes.
- [ ] Click **Publish release**. This starts `publish.yml`; the **Publish to
      PyPI** job uses the `PYPI_API_TOKEN` secret.
- [ ] Check the workflow run: tests pass, build succeeds, `twine check`
      succeeds, the `publish` job uploads the distributions.
- [ ] Verify: `pip install -U vasl-lib`, the PyPI page shows `X.Y.Z`, and the
      docs link points to the new version.

## 7. Optional live checks

- [ ] Add repository secrets `VASL_LIVE_TOKEN` and `VASL_LIVE_API_KEY` for
      **Live contract smoke tests** (`live-contract.yml`), or run it manually
      from the Actions tab. It is read-only and opt-in.

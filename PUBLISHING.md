# Publishing `letterapp` (PyPI)

Internal release notes. Not shipped with the package.

## One-time setup

You need a PyPI account with access to the `letterapp` project, plus `build`
and `twine`:

```bash
pip install --upgrade build twine
```

Create an API token at <https://pypi.org/manage/account/token/> and put it in
`~/.pypirc` (or export `TWINE_USERNAME=__token__` / `TWINE_PASSWORD=<token>`).

## Cutting a release

```bash
# 1. Bump the version in BOTH places (kept in sync on purpose):
#    - pyproject.toml  -> [project] version
#    - src/letterapp/client.py -> __version__  (sent as User-Agent)

# 2. Clean and build the sdist + wheel.
rm -rf dist
python -m build

# 3. Inspect the artifacts.
twine check dist/*

# 4. (Optional) Upload to TestPyPI first.
twine upload --repository testpypi dist/*

# 5. Publish for real.
twine upload dist/*

# 6. Commit the bump and push the tag.
git add pyproject.toml src/letterapp/client.py
git commit -m "v0.1.0"
git tag v0.1.0
git push --follow-tags
```

## Versioning policy

While the wire format is pre-1.0:

- **patch** (`0.1.0 -> 0.1.1`) - bug fixes, doc tweaks, no surface change
- **minor** (`0.1.0 -> 0.2.0`) - new options/methods, behavior changes
- **major** (`0.x -> 1.0.0`) - only once the HTTP API and signatures are stable

Keep `__version__` in `src/letterapp/client.py` in sync with the version in
`pyproject.toml` - it is sent as the `User-Agent` so we can grep server logs
for outdated clients.

## What lives where

- `src/letterapp/client.py` - the entire client. All public surface.
- `src/letterapp/__init__.py` - re-exports `Letter`, `LetterError`, `__version__`.
- `pyproject.toml` - hatchling build config, metadata, version.
- `README.md` - PyPI landing page.
- `LICENSE` - MIT.

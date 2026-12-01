# Software Bill of Materials (SBOM)

This project publishes a CycloneDX SBOM for its Python dependencies when a
`v*` tag is pushed. The CI workflow also runs `pip-audit` (non-blocking) on
every push/PR to surface known vulnerabilities early.

## Generate an SBOM locally

The CLI is named `cyclonedx-py`; it is shipped by the `cyclonedx-bom` package:

```bash
python -m pip install --upgrade pip cyclonedx-bom pip-audit

# From the pinned requirement list (includes Windows-only extras via markers)
python -m cyclonedx_py requirements requirements.txt \
  --output-format JSON --output-file sbom.json

# Optional: from the installed environment of the current machine
python -m cyclonedx_py environment \
  --output-format JSON --output-file sbom-environment.json

# Optional vulnerability report (JSON, not an SBOM)
python -m pip_audit --format json --output pip-audit.json
```

`sbom.json` is a CycloneDX JSON document. `requirements.txt` declares
`pywin32`/`comtypes` only for Windows, so a requirements-based SBOM lists them
while an environment-based SBOM generated on Linux will not.

## Where the SBOM goes

- **Automatic (tag releases):** `.github/workflows/release.yml` runs on `v*`
  tags, generates `sbom.json` (or `pip-audit.json` if `cyclonedx-py` is not
  available), uploads it as a workflow artifact, and attaches the artifact to
  the GitHub release generated from the tag.
- **Manual:** upload `sbom.json` as a release asset on the GitHub release page,
  or attach it to a security/compliance ticket alongside the release tag.
- **Container:** for image-level attestations you can additionally build with
  `docker buildx build --sbom true ...`; that is separate from the Python
  dependency SBOM described here.

## Repository status caveat

This workspace has **no git repository yet**. Until it is initialized and
pushed to GitHub:

- `git status` / `git tag` will fail locally.
- `.github/dependabot.yml`, `.github/workflows/ci.yml`, and
  `.github/workflows/release.yml` are inert — GitHub only reads them from a
  remote repository.
- Pushing a tag such as `v1.0.0` after the first push is what triggers the GHCR
  image publish and the release with the attached SBOM.

To activate: `git init`, add the GitHub remote, commit, push the branch, then
`git tag v1.0.0 && git push origin v1.0.0`.

## Summary / 改动说明

- What changed and why:
- Related issue (if any):

## Scope / 涉及模块

- [ ] `src/teamupd/` or `src/trisession/` (Python stdlib core)
- [ ] `window/kimi_vendor/` (Web workbench UI)
- [ ] `desktop/` (Tauri v2 Rust desktop shell)
- [ ] `docs/` or `README*.md`
- [ ] `tests/`

## Verification / 自测清单

- [ ] Pure LF line endings (`CR=0`) on all modified/added files
- [ ] `python scripts/repo_hygiene_check.py` passes
- [ ] `PYTHONPATH=src python -B -m unittest discover -s tests -p "test_*.py"` (or `pytest -p no:xonsh`) passes
- [ ] `node --check` passes for touched JS files (if applicable)
- [ ] `cargo check && cargo test --lib` passes in `desktop/src-tauri` (if applicable)
- [ ] No new third-party Python runtime dependencies and no secrets/private paths committed

## License / 许可确认

By submitting this pull request, I agree that my contribution is licensed under the repository's root `LICENSE` (`MITNC-1.0` / `LicenseRef-MITNC-1.0`).

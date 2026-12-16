## Summary
<!-- One paragraph: what changed and why -->

## Type of change
- [ ] Bug fix
- [ ] Feature
- [ ] Platform / infra change
- [ ] Documentation only

## Blast radius (required for infra changes)
<!-- Complete this section if you touched: Dockerfile*, providers.py, config.py,
     docker-compose.yml, .env.example, retriever.py, or infra/*.tf -->

| Component | Who is affected | Rollback path |
|---|---|---|
| | | |

Infra changes require a second reviewer before merge.

## Eval gate
- [ ] `python -m pytest evals/ -v` passes locally OR
- [ ] CI eval gate passes (link: )
- [ ] TESTING_RESULTS.md updated if scores changed

## Checklist
- [ ] No secrets committed
- [ ] `.env.example` updated if new env vars added
- [ ] CHANGELOG.md entry added
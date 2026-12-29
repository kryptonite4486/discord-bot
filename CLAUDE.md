# LastZ Assistant

## Workflow: build, test, promote

Details: `docs/testing-bot.md`. Never merge into `master` or restart production by hand.

1. **Build** on a branch in its own worktree. Run
   `RUN_VISION_TESTS=0 python -m unittest discover -s tests` with the main checkout's `.venv`.
2. **Test**: commit, merge `master` in, then `scripts/release.sh test` puts the branch on the
   testing bot. If another branch is being tested, don't take it over without asking.
   Check the change in Discord: ask the user to try it, or use the `discord-e2e` skill if they
   ask you to. Only after that, `scripts/release.sh pass "what was tested"`.
3. **Promote** only when the user asks to merge, push, deploy or promote:
   `scripts/release.sh promote`. It merges, restarts production and pushes. Use `--untested`
   only if the user says to skip testing. Stop the testing bot afterwards.

Never run `pass` for something that wasn't checked in Discord.

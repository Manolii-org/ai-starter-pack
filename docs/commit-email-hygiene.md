# Commit email hygiene

This repository is public. Every commit's author and committer email is published with it, and
history is never rewritten here: consumers pin full commit SHAs, and a rewrite would break them.
So the only control is to use a non-personal address **before** committing.

## Maintainers

1. GitHub → Settings → Emails: tick **Keep my email addresses private** and
   **Block command line pushes that expose my email**.
2. Copy your noreply address (`<id>+<login>@users.noreply.github.com`) from that page.
3. Set it for this checkout (or globally):

   ```bash
   git config user.email "<id>+<login>@users.noreply.github.com"
   ```

4. Check before pushing: `git log --format='%h %ae %ce' <base>..HEAD` must show only noreply addresses
   for every commit the push introduces. Use the branch the push builds on as `<base>`.

Commits made in the GitHub web UI already use the noreply address once step 1 is done.

## Agents and automation

- GitHub Apps commit as `<app-slug>[bot]` with `<id>+<app-slug>[bot]@users.noreply.github.com`.
  Prefer App identities for automated commits.
- A job that commits with the git CLI must set `user.name` to `github-actions[bot]` and `user.email`
  to `41898282+github-actions[bot]@users.noreply.github.com` itself. `GITHUB_TOKEN` only
  authenticates the push; it does not set the commit identity.
- Cloud coding agents (Claude, Codex, Cursor, Devin) commit with the identity configured in their
  environment. Set `user.email` to a noreply address in the environment's setup, never a personal
  mailbox.

## Existing history

Two personal addresses already appear in older commits (security review, 2 Dec 2026). They stay:
do not rewrite history, force-push or re-tag to remove them. Rotate anything those addresses
protect (for example, enable 2FA and phishing filtering on the mailboxes) instead.

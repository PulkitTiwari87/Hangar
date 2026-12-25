# Handover, 2026-12-25

Everything in the plan is built. **Nothing is committed or pushed**: your last commit is still `6072316`.

## Done

- **Git workspace** for your own folders: status, commit, branches, sync; stash, merge, rebase, cherry-pick, revert, reset and conflicts; AI help that only suggests; blame, reflog, tags, bisect, worktrees, submodules and a read-only git console.
- **Windows CI fix.** Your last push failed on Windows with Python 3.10 (how Docker was looked up).
- **Packages and Pages.**
- **Running it for others:** a public https address behind your own proxy, size and time limits, `backup` and `restore`, and `docs/deploy.md`.
- **Two faults found in review and fixed:** request smuggling behind a proxy, and aborting a conflicting stash losing staged work.
- Landing page, README, SECURITY.md and a new workspace screenshot.

## How it was checked

- Full test suite on the final code: results below.
- In a real browser: stage, commit, push, merge with a conflict, AI preview (with a stand-in, nothing sent), history page, packages, and a published site on its own host name.
- The first nine commit commands below were run on a full copy of this folder: the result matched the code exactly and there was no co-author line. The tenth was added later; its snapshot was compared with your files.

### Test results

On the final code (ten commits; the tenth changes only the README):

- **Windows** (Python 3.12, checked 2026-12-25 afternoon): 206 tests, none failed, 12 skipped because Docker was not running. Those 12 passed that morning, on the same code, with Docker.
- **Linux** (Ubuntu, Python 3.12): 206 tests, none failed, 13 skipped (12 need Docker, 1 is Windows-only).

The first Linux run found one real bug the smaller runs had missed: the new Pages settings call had replaced the wiki's page list. That is the ninth commit, with a test so two calls can't share a name again.

## Not tested

- Real Claude API calls from the workspace.
- Writing to real GitHub repositories.
- A real proxy and domain.
- Python 3.10 itself (not installed here), and GitHub's own test run for these commits.

## Left

Nothing from the plan. Later ideas are at the end of `docs/plans/2026-12-24-hangar.md` (notifications, comments on diff lines, branch protection, webhooks, SSH). The older screenshots on the landing page predate the new tabs.

## Commit commands

Run these in this folder, in PowerShell, one line at a time and in order, **within about two weeks** (git may later clean up the saved snapshots). If one reports an error, stop there.

```powershell
git read-tree ad08c5f26f0779276f1753d40ce9ae5ab4190307; if ($?) { git commit -q -m "Add a git workspace: status, commit, branches and sync" }
```
```powershell
git read-tree c0af243705d6f1bf9f1dfd63bfe219d3c432a0fe; if ($?) { git commit -q -m "Find Docker only in folders named in full (fixes Windows CI on Python 3.10)" }
```
```powershell
git read-tree dcc48d271a55387212b1eab507e68071eae7c409; if ($?) { git commit -q -m "Workspace: stash, merge, rebase, cherry-pick, revert, reset and conflicts" }
```
```powershell
git read-tree e414b64b29e0fc2d73de1fdb2627e0d09be5bf91; if ($?) { git commit -q -m "Workspace: AI help that only suggests, and shows what it sends" }
```
```powershell
git read-tree aa6948a55f6fd0cc3a4a519d988baeebd5738cac; if ($?) { git commit -q -m "Workspace: blame, reflog, tags, bisect, worktrees and a read-only git console" }
```
```powershell
git read-tree f2368f02895dcef9cf2628acbe82613f9ae6b773; if ($?) { git commit -q -m "Add packages and pages" }
```
```powershell
git read-tree 1d6dbf6234c5959d5a17cc7ae8e248e703bd5545; if ($?) { git commit -q -m "Add a public address, request limits, and backup and restore" }
```
```powershell
git read-tree 85a962d1b302f106943853d7f91cac1817e3fd67; if ($?) { git commit -q -m "Fix request framing and stash safety; update the landing page and docs" }
```
```powershell
git read-tree 7f0a95d2c5267c853b245b1354c0c2f563ce79c3; if ($?) { git commit -q -m "Fix the wiki page list, which the Pages settings call had replaced" }
```
```powershell
git read-tree c20b0f8f395864bbe179ca1c117698a492e03f39; if ($?) { git commit -q -m "Rewrite the top of the README and add the missing commands" }
```

Then push once, after the last one (the first commit alone still has the Windows CI failure, and commits 6 to 8 have the wiki fault the ninth fixes):

```powershell
git push
```

This file is not part of those commits. Keep it, or delete it when you are done.

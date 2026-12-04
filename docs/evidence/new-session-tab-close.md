# New Session tab close regression

The saved-layout refactor restored the start tab every time Sessions' layout
was read or changed. Commit `93b3150` had removed its pin, but this later
restoration made the tab immediately reappear after closing.

Only a missing layout now receives the default start tab. Existing layouts,
including an empty saved layout, are respected. The default project's first
load still starts with New Session when no layout file exists. Plugin fixed
tabs retain their existing behavior. New session in the sidebar reopens the
creation tab without stopping existing sessions.

Verification on 2026-12-04:

- Both added store regressions failed before the fix, with the start tab
  reappearing in an empty layout and beside an existing session.
- The new Chromium scenario reproduced the failure against the original UI.
- `npm test`: 291 tests passed across 34 files.
- `scripts/build-ui.sh`: TypeScript and production build passed.
- The 11 existing scenarios in `ui/e2e/tabs.spec.ts` passed. The new scenario
  initially stopped on an ambiguous navigation selector after confirming
  close/reload; after correcting its selectors, its focused rerun passed.
- The new browser scenario verifies close/reload/reopen with only the start
  tab, successful session creation, close/reload alongside that running
  session, its reattached terminal, and reopening New Session again.
- `git diff --check` passed.

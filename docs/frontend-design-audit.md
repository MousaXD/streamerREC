# Frontend redesign review — Cycle 10

Scope: baseline `f290cb049bc2aac01ca316ee890645297b8722dc`;
static review of `index.html` and related hardened response policy.
No live browser access, authentication, production data, external asset
loads, or runtime changes. Findings are source-based, not a claim of
rendered accessibility conformance.

## Baseline evidence and priorities

The baseline has an account-first recording library, persistent top
navigation, dense channel cards, settings panes and a playback/analytics
modal. Keep the existing mental model and actions; improve hierarchy,
spacing, alignment and visual grouping rather than duplicating navigation
or adding speculative metrics.

### Contrast and typography

WCAG relative-luminance ratios calculated from the baseline hex tokens
in `index.html:10–25` (opaque color pairs, rounded to two decimals).
Normal-size text should reach 4.5:1; essential control outlines and
meaningful non-text graphics should reach 3:1 against adjacent colors.
Translucent badges need separate compositing checks.

| Foreground / background | Ratio | Finding |
| --- | ---: | --- |
| Dark muted #5d6472 / card #15171e | 3.01 | Insufficient for ordinary text |
| Light muted #8b93a0 / white | 3.10 | Insufficient for ordinary text |
| Inherited green #34d399 / light panel2 #fafbfc | 1.86 | Insufficient |
| Inherited warning #fbbf24 / white | 1.67 | Insufficient |
| Inherited blue #60a5fa / white | 2.54 | Insufficient |
| Red #e11d48 / dark card #15171e | 3.81 | Insufficient for normal text |
| White / red #e11d48 | 4.70 | Pass for opaque button fill |
| Dark dim #9aa1af / card #15171e | 6.90 | Pass |
| Light dim #4d5560 / white | 7.54 | Pass |

Use separate foreground, surface and solid-action semantic tokens in
both themes; a saturated brand color that works as a fill is not
necessarily readable as text. Preserve literal status words and do not
encode recording, warning, verified or unknown solely by color. Use
readable 13–14px ordinary secondary text as a design target, not tiny
9.5–11px monospace for important status or instructions. Reserve
monospace/tabular numerals for time, sizes and diagnostics. Use existing
system fonts only.

### Hierarchy, layout and interaction

- Keep one obvious primary action per area, with clearly separated
  destructive actions. Channel cards should prioritize creator identity,
  recording/live/unverified state, capture freshness and explicit action
  labels; avoid filling every metric with a high-emphasis badge.
- Preserve the account-first recording library, filter scope, exact
  pagination totals and page navigation. Group playback, measured
  analytics, transcription and clip controls into scannable sections.
  Keep settings readable and related controls grouped, without hiding
  the maintenance, backup verification or storage uncertainty notices.
- Test at narrow mobile widths and 200% zoom using synthetic fixtures:
  no clipped headings/buttons, overlap, horizontal page overflow, or
  unreachable content when toolbars wrap. A horizontally scrollable
  comparison table is acceptable if its scroll region is obvious.
- The existing 30px channel icon controls and 32×18px monitor switch
  are small touch targets; aim for 44px interactions where practical
  and at least 24px under WCAG 2.2 target-size exceptions/guidance.
  Keep the accessible switch name and checked state, current navigation
  state, native buttons, and existing focus restoration after polling.
- Strengthen focus-visible outlines for text/number inputs and selects,
  not just toolbar controls. Respect prefers-reduced-motion; continuous
  pulse on a recording badge is unnecessary for conveying state.
- Add/channel/account overlays currently lack consistent dialog
  semantics, and several visible form labels are not associated with
  controls (addQ/addF/addKeep/addDur/chQ/chF/chKeep/chDur/chNotes).
  Provide a labelled dialog, focus entry/return, topmost-only Escape,
  and prevent hidden/background controls from receiving keyboard focus.
  Preserve mandatory sign-in behavior and do not let Escape bypass it.
  The existing player Escape handler is global when playerId is set;
  nested dialogs need explicit topmost handling. The native backup
  folder dialog already provides a useful semantic model.

## Privacy and analytics acceptance checks

The baseline uses system fonts, embedded data-URI SVG for local icon
assets and same-origin API calls. Its static GitHub issue link requires
an explicit click; it is not an asset dependency. Hardened response
policy in `main.py:307` restricts connections to self, images to
self/data/blob, and media to self/blob, with no external frames and a
no-referrer policy. Do not relax that policy, add third-party scripts,
fonts, analytics, remote icons or CDN images. The channel avatar
template interpolates an HTML-escaped server-provided URL; HTML
escaping is not a URL allowlist. Prefer an explicitly same-origin local
avatar path or initials fallback. Keep text escaping and safe DOM
assignment for every creator/title/log/API-derived value; avoid adding
untrusted inline event-handler arguments. Do not expose additional
paths, tokens, account details or raw diagnostic payloads in new panels.

Existing analytics semantics are worth preserving:

- Viewer coverage is based on measured observations and target sampling
  intervals; sparse samples and refused access are explicitly described.
  The chart breaks long sampling gaps and does not extrapolate them.
  A peak or average is observed, not necessarily a broadcast-wide value.
- Like rates describe measured intervals, not estimated activity in
  missing periods; retain the distinction from last reported room total.
  Engagement missing data remains unavailable rather than assumed zero.
  Broker refusal and rate limit are local classifications with unknown
  upstream reason. Do not label gift counts as revenue or complete
  provider totals.
- Storage review reports logical/receipt bytes and bounded partial scans,
  not reclaimable disk capacity or freshly verified remote bytes. Keep
  unknown/partial/stale labels. Do not calculate headline totals from
  only one page of server-paginated accounts, or present stale status as
  current. Any new summary must state its actual data scope and freshness.
- Preserve confirmation and disabled states on maintenance, backup
  mutations and clip creation. A redesigned button must not create an
  additional write, refresh-provider request, retry, or inferred action.

Keyboard-accessible chart moment buttons already provide some
alternatives to pointer selection; retain them. Full timeline keyboard
navigation, accessible textual data tables and zoom/assistive-technology
checks require separate synthetic browser validation.

## Redesign cross-review — intermediate source

Reviewed the frontend worker's in-progress `index.html` diff (blob
`8496545` as reported by Git). This is a real intermediate source
snapshot, **not** the finished CSS or a rendered screenshot.

The dashboard adds a clear workspace title, channel collection heading,
distinct operational section, and four summary tiles. The summary
derives from the complete loaded channel collection rather than the
filtered list; unknown/loading and last-received snapshots are explicitly
labelled. The capture counter includes starting or recording records,
not a claim that media has already been written. The reported-live
counter excludes unknown live checks; use wording that makes the
snapshot scope clear, not a claim of real-time verification. Existing
capture freshness and observed peak labels remain. The new maintenance
notice points to the existing controls and does not add a mutation.
No new external dependency or asset request was present in this diff.

Intermediate palette calculations from the actual changed tokens:

| Foreground / background | Ratio |
| --- | ---: |
| Dark muted #9198a7 / card #1a1c21 | 5.89 |
| Dark dim #b5bac5 / card | 8.76 |
| Dark green #34d399 / panel2 #202229 | 8.26 |
| Dark warning #fbbf24 / card | 10.21 |
| Dark blue #60a5fa / card | 6.70 |
| Dark accent #e64969 / card | 4.48 |
| Dark accent / panel2 | 4.18 |
| Dark accent / 13% accent-tinted card | 3.92 |
| White / dark primary #c52d50 | 5.43 |
| Light muted #626c7c / white | 5.31 |
| Light dim #4b5362 / white | 7.74 |
| Light green #08764f / panel2 #f6f7f9 | 5.27 |
| Light warning #946000 / white | 5.34 |
| Light blue #245db5 / white | 6.35 |
| Light accent #b92148 / white | 6.22 |
| Light accent / 8% tinted white | 5.49 |
| White / light primary #b92148 | 6.22 |

Most previously failing opaque text pairs now pass 4.5:1. Dark accent
foreground remains insufficient, especially on tinted badges. Recommend
a lighter dark accent foreground and use the separate primary fill for
white-text buttons and stop controls. The intermediate CSS still assigns
some buttons the foreground accent as their background; the final
cascade must be checked. This finding and the baseline priorities were
reported to the lead. Contrast values do not establish focus-state,
hover-state, disabled-state, composited surface or rendered conformance.

### Follow-up source snapshot

The subsequent frontend source blob
`6274e504ff1ca7f29b353843e227867dac50687e` resolves the dark accent
finding. It uses #f06a84 for the foreground accent, a 10% tint of
#e64969 for accent surfaces, and #c52d50 for the solid action fill.
Recalculated contrast:

| Foreground / background | Ratio |
| --- | ---: |
| Dark accent / card | 5.76 |
| Dark accent / tinted card | 5.22 |
| Dark accent / panel | 5.89 |
| Dark accent / tinted panel | 5.33 |
| Dark accent / panel2 | 5.37 |
| Dark accent / tinted panel2 | 4.85 |
| White / dark primary | 5.43 |

The reviewed cascade now applies the primary fill to solid action and
stop buttons, broadens focus-visible outlines to inputs, selects,
summary and links, and adds reduced-motion handling. It removes the
continuous recording pulse. The responsive desktop sidebar and mobile
navigation preserve existing view controls; card spacing, typography
and analytics grouping are substantially improved in source. Desktop
icon actions are 36px and mobile 40px, while the monitoring switch
remains 38×22px. Mobile account metric text can still be 10px. These
remain usability targets for rendered verification. The add/channel/
account dialog semantics, focus management and some form-label
associations remain baseline limitations in this snapshot.

No added external URL, font/import, script/link, fetch or dynamic src
assignment was found in the changed lines of this snapshot. No
production or provider requests were performed. The snapshot remained
uncommitted at inspection, so record its exact blob rather than
claiming it is the final integrated release.

### Validation limits

Source review, deterministic color arithmetic and Git diff checks only.
No browser was launched and no runtime layout, keyboard, screenshot,
screen-reader or production API test was executed by this reviewer.
Final frontend source review remains necessary when its changes are
committed; do not treat this intermediate snapshot as final sign-off.

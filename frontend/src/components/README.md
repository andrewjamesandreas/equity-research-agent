# Shared interface components

The document root in [styles.css](../styles.css) owns the Research Desk palette,
fonts, and shared control states. Every route inherits them, including loading
and error screens. The [desk stylesheet](research-desk.css) owns layout and
publication-specific details. Each component below keeps its own styles in a
CSS Module beside it.

## Page shell

[ResearchDesk.tsx](ResearchDesk.tsx) provides `DeskShell`, which frames every
page with a header and the [footer](SiteFooter.tsx) that names the data
sources.

[SiteHeader.tsx](SiteHeader.tsx) has two variants:

| Variant | Contents |
| --- | --- |
| `PublicHeader` | Brand, **Memo** and **Questions** links to the Apple example, and one action link. The action defaults to **Sign in**. |
| `SignedInHeader` | Brand, **Workspace** and **Custom research**, the remaining allowance, the account, and **Sign out**. Below 760 px they collapse behind a **Menu** button. |

[WorkspaceShell.tsx](WorkspaceShell.tsx) wires `SignedInHeader` to the session.
Pages inside the workspace pass it the allowance from `useResearch`.

## Layout pieces

| Component | Use |
| --- | --- |
| [HeroBand](HeroBand.tsx) | White opening band: kicker with a square marker, level-one heading, lede, meta line on a hairline, actions, and an optional right-hand slot. Set `asideAlign="end"` to sit that slot level with the foot of the intro, and `narrowHides` to leave the lede, meta line, or slot out below 760 px. |
| [KeyFigures](KeyFigures.tsx) | Headline figures split by hairlines, four across or two across below 760 px. Each has a label, value, change, and detail. Pass saved figures only. |
| [Panel](Panel.tsx) | White panel with a 1 px border, 3 px radius, and an optional small heading. |
| [StatusMarker](StatusMarker.tsx) | Status text beside an 8 px square. Job and question statuses choose a `tone`; [job-status.ts](../features/research-jobs/job-status.ts) and [question-coverage.ts](question-coverage.ts) map their statuses to tones. |

## Question tracker

[QuestionTracker.tsx](QuestionTracker.tsx) shows saved question coverage as one
square per assessment, coloured by status. The **Questions** tab of the public
memo and of saved jobs uses the full size. The public memo landing uses the
compact size in its question-coverage panel.

| Prop | Use |
| --- | --- |
| `questions` | Saved assessments in their saved order. Counts come from these only. |
| `size` | `full` (default): a heading such as "84 of 104 answered in full", then one row per category with its answered count. `compact`: the answered figure above one grid of squares in saved order, sized to the container. |
| `selectedId` | Assessment ID marked as the current square. |
| `hrefFor` | Link for each square. Defaults to `#questions/<assessment ID>`, which opens that question on the **Questions** tab. |
| `onSelect` | Optional. Called instead of following the link on a plain click or **Enter**. The **Questions** tab uses it to select a question without scrolling. |

The tracker is one tab stop. Arrow keys, **Home**, and **End** move focus
between squares, and the focused square shows a cobalt outline. `CoverageLegend`
renders the four statuses as square markers for the tracker's key.
[question-coverage.ts](question-coverage.ts) holds the shared status labels and
tones, category names, answer summaries, and cited passage counts.

[Primitives.tsx](Primitives.tsx) provides accessible feedback and the session
loading view.

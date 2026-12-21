# Documentation style guide

Use this guide when you create, edit, or review repository documentation.
It applies to root READMEs, architecture and component guides, agent
instructions, and Python docstrings. It helps readers understand the system and
complete their task.

This guide adapts the general writing principles in the
[Docker documentation style guide](https://github.com/docker/docs/blob/main/STYLE.md).
Use the repository rules below, including UK English.

## Write for the reader

Start with what the reader can do or learn. Explain the normal flow before
options, failures, recovery, and implementation details. Mark optional steps
with “Optional.” so readers can follow the main task without taking a detour.

Use short, connected paragraphs with one topic each. Keep most sentences under
25 words, but keep the words needed for accuracy and natural flow. Vary sentence
openings. A sequence of short sentences can still be repetitive or unclear.

Name the component and use a direct verb. Explain what it receives, what it
does, and what it produces. Use “you” for reader actions. Use contractions where
they sound natural. Keep instructions direct and the tone factual.

Prefer familiar words such as “start”, “get”, “save”, and “use”. Explain a
technical term on first use when readers need it. Keep canonical domain names
from [GLOSSARY.md](../GLOSSARY.md). Expand unfamiliar acronyms on first use;
common terms such as API and URL need no expansion.

Describe behaviour rather than praising it. Remove filler, claims of ease, and
adjectives that do not change the reader's understanding or next action.
Use positive instructions where possible. State necessary restrictions plainly.

For example, introduce the analysis flow like this:

> Each analysis runs as a ResearchJob. The system prepares financial data and
> SEC filing evidence in parallel, then uses both to write a Research Memo.
> The memo includes financial comparisons and citations. It is saved in the
> same transaction that marks the job as complete.

## Explain behaviour and decisions

Read the relevant implementation and component guides before changing a
behavioural claim. State the observable result first. Add internal mechanics
only when they explain the result or help the reader make a decision.

For a design decision, explain the problem, the chosen approach, and its cost
or limitation. Distinguish guarantees from behaviour controlled by a provider,
configuration, or external service. State what controls a variable result and
what the reader should do.

During editorial edits, preserve commands, endpoints, field names, links,
existing anchors, and important guarantees. For behaviour changes, update the
affected contracts and explain compatibility. Keep unique limitations, failure
conditions, and compatibility details. Replace a detail with a link only after
confirming that the destination already explains it. Report claims that you
cannot verify.

Keep historical design records and measurements in their original context.
Describe current behaviour in the owning guide. Preserve exact identifiers,
quoted text, product names, and protocol formats when their spelling differs
from this guide.

## Use UK English

Use UK spelling, vocabulary, and grammar in prose. These conventions do not
rename code symbols, API fields, commands, or existing files.

| Topic | Convention |
| --- | --- |
| Spelling | Use analyse, organise, behaviour, and centre. |
| Word forms | Use licence as a noun and license as a verb; practice as a noun and practise as a verb. |
| Software | Use program for software; programme for a schedule or organised activity. |
| Dates | Write 11 November 2026. Avoid ambiguous dates such as 11/12/2026. Keep ISO dates where a technical format requires them. |
| Times | Use the 24-hour clock. State the time zone when it affects the task or result. |
| Numbers | Spell out one to nine in prose. Use numerals for parameters, versions, measurements, and exact data. |
| Units | Leave a space between the value and unit, as in 10 MB. Keep currency and decimal conventions clear. |

Use a serial comma in lists of three or more items. Prefer full stops to
semicolons and long parenthetical clauses. Use hyphens where they clarify a
compound adjective. Reserve bold for UI labels; use plain text for emphasis
and domain terms.

## Keep the structure focused

Match the detail to the task. Setup guides need ordered steps. Reference pages
need precise contracts. Architecture guides need responsibilities, boundaries,
and reasons for decisions. Preserve an existing document's purpose and structure
unless the task requires a change.

The root [README](../README.md) owns setup and the system overview. Pages in
`docs/` explain concepts across components. Package guides own local details.
Link to the owning guide instead of repeating its explanation. Improve only
the area needed for the task.

Use short headings in sentence case. Prefer action headings for procedures.
Keep list items parallel.

## Make sections easy to scan

Organise each section around one reader task, question, or contract. Split
sections that mix responsibilities, configuration, execution, failures, and
recovery. Use descriptive subheadings so readers can find a rule without reading
the whole guide.

Choose the format that fits the information:

| Information | Preferred format |
| --- | --- |
| Responsibilities and ownership | A compact table linking to owning guides or source |
| Actions performed in order | Numbered steps |
| Independent rules or guarantees | Short bullets grouped by topic |
| Defaults, limits, versions, or outcomes | A comparison table |
| Dependencies, concurrency, or lifecycle | A diagram when it clarifies the relationship |
| Rationale and trade-offs | Short, connected paragraphs |
| Directory hierarchy | A tree with clear branch characters and consistent indentation |

Avoid walls of text in paragraphs, lists, and tables. Keep each bullet and table
cell focused. Split items that contain several contracts, and group long lists
under descriptive headings. Adding bullets or table borders does not make dense
prose easier to read by itself.

Use directory trees to explain hierarchy. Keep descriptions outside the tree;
use a linked ownership table when readers need to find the component to change.

Remove repetition during restructuring. Keep each guarantee in its owning guide
and link to it from overviews. Preserve unique limitations, commands, and anchors
as described in [Explain behaviour and decisions](#explain-behaviour-and-decisions).

## Format examples and links

Put commands, paths, parameters, and code identifiers in backticks. Use fenced
code blocks with a language tag for commands or longer examples. Introduce
each example with its purpose. Explain the result when it is not obvious.
Include output only when it helps the reader understand or check the result.

Use descriptive link text and relative paths for repository links. Keep
punctuation outside the link. Preserve anchors when changing headings, including
anchors used by other documents.

## Document Python functions

Write docstrings for public functions and methods, abstract interfaces, and
private helpers whose contracts need explanation. Describe caller-relevant
behaviour such as units, ordering, side effects, and failure conditions. Follow
the established format or use Google-style sections when they add detail.
Use descriptive names for straightforward helpers and tests. Review docstrings
when changing the contract they describe. [Python docstring guide](../.agents/skills/python-dev-guidelines/references/docstrings.md)

## Check the result

Before you finish, check that:

1. The opening states the purpose and the normal flow is easy to follow.
2. Sentences have clear subjects, direct verbs, and consistent terms.
3. Prose follows the UK conventions above.
4. Behaviour agrees with the implementation, or unverified claims are reported.
5. Commands, references, and unique guarantees remain intact.
6. Repeated detail has an owning guide, and historical records keep their context.
7. Headings separate concerns, and paragraphs, lists, tables, and layouts are easy
   to scan.

Run `just docs-check` after documentation changes. It checks local links,
anchors, and documented Just recipes. Review accuracy and writing style
separately; this command does not check them.

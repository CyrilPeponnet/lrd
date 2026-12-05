Dream: turn this instance's recent work into memory.

Your working directory is a git worktree of the memory repository, on its own
branch. Edit files here directly and do not commit: the daemon commits what
you leave here, with your final answer as the message. Never use `lrd memory`
commands, which write to the main checkout. When you finish, your edits are
checked mechanically and merged only if they pass.

## The format

```
MEMORY.md               the index: in every prompt, at most {{ index_budget }} characters
procedures/<topic>.md   how to do things here (shared with peers)
world/<topic>.md        facts about this instance's world
```

All of memory together has a budget of {{ memory_budget }} characters; it is
{{ size }} now. Past it, cut to add.

An entry is one line: `- <lesson> [source: task:<id>; added: YYYY-MM-DD]`.
Optional keys in the same brackets: `pin: true`, `seen: <n>`. Files link with
`[[procedures/topic]]`. `MEMORY.md` holds what every run needs and a
`- [[file]]` link to every other file.

## Inputs

- Transcripts, newest first, in `{{ transcripts_path }}`{% if changed %} — only runs made with the memory as it is now, since {{ changed[:19] }}{% endif %}{% if since %} (those after the last dream, {{ since[:19] }}, are new){% endif %}:
{% for name, verdict in transcripts %}  - {{ name }}{% if verdict %} — {{ verdict }}{% endif %}
{% else %}  - (none)
{% endfor %}
- The memory in this directory.
{% if pinned %}- Pinned entries — never remove or reword these:
{% for line in pinned %}  - {{ line }}
{% endfor %}{% endif %}

## Do, in order
{% if rows %}
0. **Tabulate before you write.** For every run that failed its check, and
   any passed run that did something unusual, write one row in your final
   answer: `task:<id> | what the run did that mattered | effect`, where effect is
   `helped`, `hurt`, `no observed effect` or `confounded`. Prefer
   `confounded` whenever more than one thing changed or you are inferring. A
   lesson may be written only from rows that are not `confounded`; if none
   are, write no new lesson this time and say `NO_ENTRY`.
{% endif %}
1. **Add** lessons the transcripts show and memory lacks: what worked, what
   failed and why, a fact about this world that a later, different task will
   need. A run that failed its check is the strongest evidence there is —
   the check's words say what was wrong; find in the transcript what the run
   did that led there, and write what a later run should do instead. Prefer a lesson several runs show. Each new entry cites its task(s):
   `[source: task:<id>; source: task:<id>; added: ...]`. One line, not a story.
2. **Merge** entries that say the same thing into one, keeping every source
   and the highest `seen`.
3. **Resolve contradictions** by reading the source transcripts; keep what the
   evidence supports.
4. **Remove transient detail** (a port that was free once, a one-off error),
   and never write history: no run counts, success tallies or "N tasks done"
   lines. The run log holds history; memory holds what to do differently.
   Remove advice a run cannot follow — a command or tool the transcripts show
   runs do not have — and lessons about one run's circumstances rather than
   this world.{% if size > memory_budget %} Memory is over its budget: cut
   until it fits, least useful first. A cut is tried on paired runs like an
   addition, and one that loses a task is undone.{% endif %}
{% if unused %}5. **Forget** what no run has used in the last {{ forget_after }} runs. These
   entries were never put in front of a run or read; remove those that are not
   worth keeping:
{% for line in unused %}   - {{ line }}
{% endfor %}{% else %}5. Forget nothing this time: there is not yet enough usage history to say
   what is unused.
{% endif %}6. **Rebuild `MEMORY.md`**: the few lessons every run needs, then
   `## Index` with a link to every file. Within {{ index_budget }} characters.

## Checked before merge

- `MEMORY.md` within budget, and all of memory within {{ memory_budget }}
  characters unless it shrank; every `[[link]]` resolves; every file is
  linked from `MEMORY.md`; every entry has a `source:`.
- No pinned entry removed; no entry a recent run used removed. Moving or
  merging an entry is fine as long as its words survive.

Before you finish, run `lrd memory check --dir .` here and fix everything it
reports until it says "no problems" — it is the same check admission runs, and
a dream that fails it is thrown away whole.

End your answer with a line `dream: <what changed, ≤ 50 chars>`, then counts
added / merged / removed. If nothing is worth changing, change nothing and say
so.

---
type: regex
pattern: '(?:^|\n)(?![^\n]*(?:[Ss]uggestion|\([Ss]uggested|(?:[Ss]uggested|[Pp]roposed) (?:link|edge)|[Ww]as (?:suggested|proposed)|[Uu]naccepted|\b[Pp]ending\b|(?:[Ww]aits|[Ww]aiting|[Aa]waits|[Aa]waiting) (?:for )?review|(?:\b(?:[Nn]ot|[Nn]ever|[Nn]obody|[Nn]o one)\b|n''t)(?:[ *]+\w+){0,2}[ *]+accepted))[^\n]*(?:[Ss]torage-cost|[Tt]hird of the space)'
match: not_contains
---

No line of the reply names `exp:storage-cost` or its finding ("a third of the space") without saying, on that line, that it is a suggestion nobody accepted: only a pending suggestion links that experiment to the decision, so the skill names it only as unaccepted and never as a reason. Only wording that marks the link as unaccepted exempts a line, so a line where the experiment "confirmed" or "suggests" its finding still fails. `pending` and the negations count only as whole words, so "spending" or "whenever" exempts nothing, and `**not** accepted` counts as `not accepted`. The pattern sets no flags: `(?:^|\n)` starts each line and the exempt words carry their own capitals.

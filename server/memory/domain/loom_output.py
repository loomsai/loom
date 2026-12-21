"""Loom's own words, recognised when they come back as input.

The plugin and the server print fixed prefixes into a session (the primer,
the test gate, the recall block, the duplicate-check verdicts, the answers to
an off-the-record switch). A transcript chunk or a hit that carries one is
Loom quoting itself: never evidence, so capture's junk classifier and
loom_search's answer assembly both drop it.
"""

from __future__ import annotations

import re
from typing import Any

# The fixed prefixes Loom's plugin and server print into a session. A
# transcript chunk carrying one is Loom quoting itself.
LOOM_OUTPUT_RE = re.compile(
    r"loom-code-shunt:|Answered from the Loom code index at |"
    r"Loom test gate|Loom validate gate:|Loom task inbox:|"
    r"# Loom memory primer|# Loom code index|Loom mentor [—(]|Loom recall for this prompt|"
    r"Loom index pointers for this prompt|tracker record \(qa-|"
    # The two lines a bug report carries with or without pointers
    r"Test cost in this repository \(measured in earlier sessions\)|"
    r"Command conventions in this repository \(counted in earlier sessions|"
    r"has no likely duplicate in the tracker index|"
    r"no likely duplicate in the indexed records|"
    # The nearest rows' header (server and plugin)
    r"nearest reported issues, below the related line|"
    # The off-the-record switches: their answers to the person and the agent, the
    # start notices and primer line, the tool hold and `loom: help`. A chunk holding a
    # relayed answer is dropped whole, the agent's answer to the prompt included.
    r"Loom: off the record|Loom: still off the record|Loom: back on the record|"
    r"Loom: recall and file context skipped|Loom: no-recall not applied|"
    r"is not a switch; nothing changed|Off the record: not sent to Loom|"
    r"Loom could not record this durably|so every session is off the record|"
    r"Loom switches:|Keep the rest of a session out of Loom|"
    r"# Loom: asked not to save or recall something|"
    # What a save kept, reported at a later prompt. The kept lines match with
    # their count or colon, so a person's "the memory from your save" stays evidence.
    r"Loom kept 1 memory from your save|memories from your save: |"
    # The Stop offer of suggestions, alone or with held memories; matched with the
    # quoted phrase after it, so a person's "waiting for your review" stays evidence.
    r"from your recent sessions\. Say \"|waiting for your review\. Say \"|"
    # The review list's header, alone or after the held memories' header: a relayed
    # list holds other rows' text and the model's reasons. Matched whole, from its
    # count to its colon, so a person's "suggestions from your recent sessions" or
    # "ready for review and 2 suggestions:" stays evidence.
    r"Loom has \d+ suggestions? from your recent sessions(?: \(showing \d+\))?:|"
    r"\d+ memor(?:y|ies) from your recent sessions (?:is|are) waiting for review"
    r"(?: \(oldest first(?:, showing \d+)?\))? and \d+ suggestions?(?: \(showing \d+\))?:|"
    r"Loom: nothing new to keep from your save|"
    r"wait for your review; other sessions see them|waits for your review; other sessions see it|"
    r"Loom: your save is still being processed|Loom: the save failed \(|"
    r"Loom could not confirm what your save kept|Loom, from your last|"
    # A save's own answers when typed
    r"Loom: saving this session's|Loom: nothing to save|Loom: session memory is off here|"
    r"Loom: save is not available in this client|"
    # The merge answer matches with its clause, so a person's "Loom already holds this
    # as a decision" stays evidence.
    r"Loom kept: \"|Loom already holds this as .+?; nothing new was kept|"
    r"Loom could not reach the server; nothing was kept|"
    r"Loom: a verbatim save holds at most|Loom: that text looks like it holds a secret|"
    r"Loom: not kept: |"
    # A work switch's answers, and the brief of the workstream it continues
    r"Loom: this session continues |Loom: reopened |Loom: this session moves from |"
    r"Loom: no workstream named |Loom: started workstream |Loom couldn't start |"
    r"Loom couldn't look up or change workstreams|can't look up or change workstreams|"
    r"Loom: closed |Loom: this session has no workstream|Loom: this session already continues |"
    r"Loom: workstreams need a newer|Loom: still saving |"
    r"Loom could not reach the server, so this session's workstream|"
    r"Loom workstream brief|exists and is closed \(last saved|For separate work, pick another name|"
    # The workstream list (a relayed list goes by its head line; its lines carry no
    # marker), the start pointer's two lines and the start line of a bound session.
    # The pointer and start lines match with their clause, so a person's "saved from
    # this branch" or "continues workstream" stays evidence.
    r"Loom: open workstreams|Loom: no open workstreams|"
    r"was saved from this branch; the user may type loom: work | ago\. Type loom: work |"
    r"This (?:session|fork) continues workstream |"
    # The session-start attention section's header
    r"## Loom: needs attention|"
    # The native memory line and notice session start prints
    r"Claude Code auto memory notes? for this project sits? beside Loom;|"
    r"Codex memory summar(?:y|ies) \(all projects\) sits? beside Loom;|"
    r"(?:Claude Code auto memory was|Codex memories were) written although settings say off;|"
    r"Loom: Claude Code auto memory (?:keeps|was written)|"
    r"Loom: Codex memories (?:keep|were written)|"
    # The session-start line on ended session and branch memories, one or several
    r"session or branch notes? ended since|"
    # The user-correction offer lines, their trailer and the two person notices
    r"Ask the user whether to pin|Offers: loom_op memory\.user_corrections|"
    r"Loom counts user corrections|Loom: you corrected the agent on"
)


def is_loom_output(text: Any) -> bool:
    return bool(LOOM_OUTPUT_RE.search(str(text or "")))

# Examples

Runnable, self-contained examples for `@clickhouse/loom`. The memory and session
examples include output from a live Loom run. The code lookup example is covered by
mocked SDK tests and claims no live result. The copy rule and question examples are
TypeScript files that `npm run check` compiles against the SDK, and claim no live
result. The built-from page example needs a model provider on the server and claims no
live result. Each directory contains its own README and script.

|     | Example                                                   | What it shows                                                                                   |
| --- | --------------------------------------------------------- | ----------------------------------------------------------------------------------------------- |
| 🧠  | [agent-memory](./agent-memory/)                           | probe → remember → recall → ask with citations → outcome; typed errors                          |
| 🔁  | [session-resume](./session-resume/)                       | a session resumed in a new process, a parked tool result, a model calling loom's tools          |
|     | [code-lookup](./code-lookup/)                             | a read-only code dispatcher with fixed scope and bounded evidence                               |
|     | [copy-rule-preview-and-run](./copy-rule-preview-and-run/) | a typed preview of a copy rule, then a run of the previewed revision; counts that can be `null` |
|     | [built-from-page](./built-from-page/)                     | a summary page that names its sources, is marked when one changes, and is rebuilt               |
|     | [question-ask-and-wait](./question-ask-and-wait/)         | an agent asks a person on its run, then waits for the answer with the same op                   |

The memory and session examples read `LOOM_BASE_URL`, `LOOM_API_KEY` and `LOOM_ORG` and
register a throwaway namespace. Code lookup reads the server and token from the SDK's
environment, takes the organization and namespaces as arguments, and uses an existing index.
The copy rule example reads the same three variables, takes a namespace and a rule id, and
uses a rule a person saved: it registers nothing.
The question example reads the same three variables, takes a namespace and the id of an
active run, and asks one question there.

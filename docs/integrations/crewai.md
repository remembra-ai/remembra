# CrewAI

Use Remembra as the memory of a CrewAI crew, agent or flow. What a crew learns
in one run is there in the next, on any machine, and other tools connected to
the same Remembra project can read it too.

## Install

`RemembraMemory` needs CrewAI 1.15 or later. It comes after Remembra 0.17.8;
until the next release is on PyPI, install Remembra from GitHub:

```bash
pip install "remembra @ git+https://github.com/remembra-ai/remembra" crewai
```

On an older CrewAI with `ShortTermMemory`, `LongTermMemory` and
`EntityMemory`? See [Older CrewAI versions](#older-crewai-versions).

## Wire it into a crew

Pass a `RemembraMemory` as the crew's `memory`:

```python
from crewai import Agent, Crew, Task
from remembra.integrations.crewai import RemembraMemory

memory = RemembraMemory(
    base_url="https://api.remembra.dev",
    api_key="rem_...",              # omit for a local, auth-disabled server
    project="market-research",
    root_scope="/crew/research",    # keeps this crew's memories together
)

researcher = Agent(role="Researcher", goal="Find competitor prices", backstory="Careful and brief")
task = Task(
    description="Find what Acme charges per seat",
    expected_output="One line with the price",
    agent=researcher,
)

crew = Crew(agents=[researcher], tasks=[task], memory=memory)
crew.kickoff()
```

CrewAI does the rest. Before each task it recalls related memories into the
agent's prompt, after each task it saves the result, and agents get CrewAI's
own tools to search and save memory while they work.

`Agent(memory=...)` and a flow's `memory` take the same object.

## How it behaves

- **No extra model calls.** Remembra embeds and ranks on the server, so memory
  needs no OpenAI key or embedder on your side. A finished task and its result
  are saved together as one memory. To have CrewAI split results into separate
  facts first, pass a model: `RemembraMemory(..., llm="openai/gpt-4o-mini")`.
- **Scopes work as in CrewAI.** `root_scope`, `memory.scope(...)` and
  `memory.slice(...)` limit what is saved and recalled. Crews in the same
  project without a `root_scope` share their memories.
- **Your other memories are left alone.** Recall, `forget()` and `reset()` only
  touch what this integration saved in that project.
- **`reset()` stays inside `root_scope`** when one is set. `reset_all()`
  deletes everything CrewAI saved in the project.
- **Private memories** (`private=True`) come back only to the same `source`.
- **Nothing expires** unless you set `ttl`, for example `ttl="30d"`.
- **Failed saves are reported** through CrewAI's `MemorySaveFailedEvent`.

CrewAI's settings for its own local store (`storage`, `embedder`, scoring
weights, consolidation) have no effect here. `relevance_threshold` (default
`0.35`) sets how close a match must be.

## Direct use

```python
memory.remember(
    "Acme charges $40 per seat",
    scope="/pricing",
    categories=["competitor"],
    metadata={"source_url": "https://example.com/pricing"},
)

for match in memory.recall("What does Acme charge?", limit=5):
    print(match.score, match.record.content)

memory.forget(categories=["competitor"])   # returns how many were deleted
memory.reset()                              # clears this root_scope
```

## Older CrewAI versions

Early CrewAI releases had separate short-term, long-term and entity memory
classes. Current CrewAI has removed them, so
`from crewai.memory import ShortTermMemory` fails there. If your version still
has them, give each one a `RemembraStorage`:

```python
from crewai import Crew
from crewai.memory import EntityMemory, LongTermMemory, ShortTermMemory
from remembra.integrations.crewai import RemembraStorage

def storage(mem_type: str) -> RemembraStorage:
    return RemembraStorage(
        base_url="https://api.remembra.dev",
        api_key="rem_...",
        user_id="crew_user",
        type=mem_type,
    )

crew = Crew(
    agents=[...],
    tasks=[...],
    memory=True,
    short_term_memory=ShortTermMemory(storage=storage("short_term")),
    long_term_memory=LongTermMemory(storage=storage("long_term")),
    entity_memory=EntityMemory(storage=storage("entity")),
)
```

- Each storage only sees its own type, and its `reset()` deletes only the
  memories in the project tagged with that `memory_type`.
- Short-term memories expire after 24 hours; the others stay until reset.
- Memories saved this way are not read by `RemembraMemory`. They stay in
  Remembra and can still be found with the normal recall API.

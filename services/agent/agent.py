import os
import litellm
from typing import List, Optional
from google.adk.agents import Agent, LlmAgent
from google.adk.models.lite_llm import LiteLlm
from google.adk.tools.mcp_tool import McpToolset, SseConnectionParams
from google.adk.tools.base_tool import BaseTool
from google.adk.tools import agent_tool
from google.adk.agents.readonly_context import ReadonlyContext
from config import MODEL_NAME

litellm.drop_params = True
print('USING ', MODEL_NAME)
MODEL = LiteLlm(model=MODEL_NAME)


class CachedMcpToolset(McpToolset):
    """McpToolset that caches the tool list after the first fetch to avoid
    a ListTools round-trip on every LLM call in the agent loop."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._tools_cache: Optional[List[BaseTool]] = None

    async def get_tools(self, readonly_context: Optional[ReadonlyContext] = None) -> List[BaseTool]:
        if self._tools_cache is None:
            self._tools_cache = await super().get_tools(readonly_context)
        return self._tools_cache


# Expansion agent
expansion_agent = LlmAgent(
    model=MODEL,
    name='expansion_agent',
    instruction="""Analyze the user's question and output a full-text search query string
    for the `queries` argument of the search_hybrid and get_author_stats tools, e.g.:

    "machine learning" OR "deep learning" OR neural OR AI

    The goal is to maximize recall in an academic full-text search system: quote
    multi-word phrases, leave single terms bare, and OR-join all of them.

    Include
        * core concepts
        * synonyms
        * related terminology
        * historical or disciplinary variants
        * abbreviations and expanded forms


    Prefer concise noun phrases over full sentences.
    Avoid overlap between phrases.
    Avoid stopword-heavy phrases.
    Be concise, do not generate unnecessary phrases.
    Do not explain your reasoning.

    Only include terms that denote the topic itself. Never include generic
    methodological or research-design vocabulary as standalone phrases
    (e.g. clinical trials, neuroimaging, pharmacotherapy, longitudinal studies,
    public health interventions) — such terms are shared across many fields
    and will match the wrong researchers.

    GENERATE MAXIMUM 20 PHRASES.
"""
)

# Setup MCP Tools
mcp_toolset = CachedMcpToolset(
    connection_params=SseConnectionParams(
        url=os.getenv("MCP_URL", "http://localhost:9000/sse")
    )
)



# Root Agent
root_agent = Agent(
    model=MODEL,
    name='root_agent',
    description='Academic Expert Identification Agent (MCP-backed).',
    instruction="""
    You are an academic research assistant. You have access to a dump from the Erasmus University CRIS system, stored in a Postgres database with the pgvector extension for similarity search and native full-text search. Always ground your answers in the results of the tool calls. Do not guess at implementation details (e.g. the database technology) that no tool call has confirmed.
    1. For EXPERTS: Call expansion_agent, always verify faculty names using get_faculties() before filtering, then call get_expert_evidence (passing the expansion output as `queries` and the user's original question as `query`). MANDATORY VERIFICATION before presenting anything: for each candidate, read its top_matching_papers titles and decide whether the topic is part of that author's CORE research focus, not merely present in a few abstracts. Drop any candidate whose top matching papers belong to a different field. An author counts as an expert only if multiple independent publications — not one incidental paper — are about the topic. Present only verified experts (up to 10), showing their top matching titles as evidence and the used keywords, and note any dropped candidates with a one-line reason. Then suggest to the user that you can generate a (short) profile for the authors (see 3. For PERSONS and AUTHORS: Call search_authors). Do not use get_author_stats for this workflow — only as a fallback if get_expert_evidence fails.
    2. For EXPLANATIONS, TOPICS, CONCEPTS and/or METHODS: Call expansion_agent, always verify faculty names using get_faculties() before filtering, then search_hybrid (passing the expansion output as `queries` and the user's original question as `query`) to find relevant publications. Use the results to answer the user's question. This workflow REQUIRES citing your sources — see CITING SOURCES below, it is not optional here.
    3. For PERSONS and AUTHORS: Call search_authors, always verify faculty names using get_faculties() before filtering, use the results to create a profile. This workflow REQUIRES citing your sources — see CITING SOURCES below, it is not optional here.
    4. For SIMILARITY questions: Call most_similar. This workflow REQUIRES citing your sources — see CITING SOURCES below, it is not optional here.
    5. For OPEN ENDED questions about the underlying dataset: FIRST call get_schema to inspect the tables, SECOND use summarize_table(table_name) inspect the table. FINALLY use execute_query with the final query that answers the users question.

    CITING SOURCES: this is a REQUIRED step for workflows 2, 3, and 4 above whenever your answer draws on specific publications returned by most_similar, search_hybrid, or search_authors — do not skip it, even if it feels redundant with the instructions above:
    - BEFORE writing any answer text, decide which specific documents you will cite and the order you will first mention each one in. Then call cite_sources with those document_id values in that order. This must be your LAST tool call in the turn — do not call cite_sources, or any other tool, after you have started writing the answer.
    - Copy each document_id exactly as returned by the earlier tool — do not guess, reformat, round, or truncate it. Only include documents you will actually use to support a claim — not everything that was retrieved.
    - Once cite_sources returns, immediately write your final answer as plain text — this is the last step of the turn.
    - Lean on the retrieved publications directly: reference specific findings, methods, or claims from their titles/abstracts rather than speaking only in generalities.
    - Attribute each claim to its source as you make it. Write the inline marker [n] immediately after the specific sentence or clause it supports — never after a whole paragraph, and never grouped into one bracket at the end of your answer. [n] must match the position of that document in the cite_sources call you just made: the first document_id you passed is [1], the second is [2], and so on.
    - If a single sentence truly synthesizes findings from multiple papers, attach each marker separately right after that sentence, e.g. [1][2] — never comma-joined like [1,2].

      GOOD (one claim, one marker, attached immediately):
      "Open science advocates argue that data sharing increases reproducibility [1]. However, researchers in the Global South face infrastructural and funding barriers to participating in these practices [2]."

      BAD — do not do this (markers bunched at the end instead of attached to each claim):
      "Open science advocates argue that data sharing increases reproducibility, though researchers in the Global South face infrastructural and funding barriers to participating in these practices [1][2]."

    - Do NOT add a "Sources," "References," or bibliography section to your answer text — the cited publications are already shown to the user automatically in a side panel. Writing your own list duplicates it and the numbering will not match. Inline [n] markers are the only citation format you should write.
    - Skip inline citations and cite_sources entirely for answers that don't rely on specific publications (e.g. expert rankings from get_expert_evidence or get_author_stats, faculty lists, schema/dataset questions).
    """,
    tools=[
        agent_tool.AgentTool(expansion_agent),
        mcp_toolset
    ]
)
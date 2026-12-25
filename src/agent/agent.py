# define the agent here, han7ot hena the FivetranMCP toolset + define the model
# and get prompt as well
import json
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from google.adk.agents import Agent
from google.adk.tools.mcp_tool.mcp_session_manager import StdioConnectionParams
from google.adk.tools.mcp_tool.mcp_toolset import McpToolset
from mcp import StdioServerParameters
from .prompts import SYSTEM_PROMPT
load_dotenv()  # Load environment variables from .env file

MCP_DIR = Path(__file__).resolve().parents[1] / "fivetran-mcp"

# ADK silently ignores names the server doesn't have, so tests check this list
# (and the prompt) against the real MCP server.
FIVETRAN_TOOLS = [
    "list_metadata_connectors", "get_metadata_connector_config",
    "list_groups", "create_group",
    "list_destinations", "get_destination_details", "create_destination",
    "run_destination_setup_tests",
    "list_connections", "get_connection_details", "create_connection",
    "create_connect_card", "run_connection_setup_tests", "sync_connection",
    "get_connection_schema_config", "reload_connection_schema_config",
    "get_connection_column_config", "modify_connection_schema_config",
]

# Also the read timeout for every tool call. The MCP server allows Fivetran 30s
# per request, and ADK's 5s default would cut off setup tests.
MCP_TIMEOUT_SECONDS = 60


def read_fivetran_schema(schema_file: str) -> dict:
    """Read the request format for a Fivetran tool. Changes nothing.

    Args:
        schema_file: The path given in that tool's own schema_file description,
            e.g. "open-api-definitions/connections/create_connection.json".
    """
    path = (MCP_DIR / schema_file).resolve()
    if not path.is_relative_to(MCP_DIR / "open-api-definitions") or not path.is_file():
        return {"error": f"No schema at {schema_file!r}. Copy the path from the tool's description."}
    schema = json.loads(path.read_text(encoding="utf-8"))
    # 54 KB of connector names pointing at definitions that aren't in the file.
    schema.get("request_body_schema", {}).pop("discriminator", None)
    return schema


async def create_agent(api_key: str | None = None, api_secret: str | None = None):
    # Per-user keys when provided; fall back to .env (keeps the CLI working).
    api_key = api_key or os.getenv("FIVETRAN_API_KEY")
    api_secret = api_secret or os.getenv("FIVETRAN_API_SECRET")
    mcp_toolset = McpToolset(
        connection_params=StdioConnectionParams(
            server_params=StdioServerParameters(
                command=sys.executable,
                args=[str(MCP_DIR / "server.py")],
                # Added to a safe default environment (PATH etc.). Don't pass
                # os.environ: it holds JWT_SECRET and DATABASE_URL.
                env={
                    "FIVETRAN_API_KEY": api_key,
                    "FIVETRAN_API_SECRET": api_secret,
                    "FIVETRAN_ALLOW_WRITES": "true"
                }
            ),
            timeout=MCP_TIMEOUT_SECONDS,
        ),
        tool_filter=FIVETRAN_TOOLS,
    )
    # Gemini 3. Override with GEMINI_MODEL if you need a different tier/snapshot.
    agent = Agent(
        name="zero_to_synced",
        model=os.getenv("GEMINI_MODEL", "gemini-3.5-flash"),
        instruction=SYSTEM_PROMPT,
        tools=[mcp_toolset, read_fivetran_schema]
    )

    return agent, mcp_toolset

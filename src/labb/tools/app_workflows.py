"""The workflows of the app a chat belongs to: making, changing, trying and publishing them. The
tools come from the server's workflow MCP server (server/studio/mcp_server.py), which fills TOOLS
when the server starts (`tools.register`); in the terminal there are none. Offered only in an app's
own chat (`configurable["app"]`), like the `apps` toolset."""

LABEL = "This app's workflows"
DESCRIPTION = "Make, change, try and publish the workflows of the app this chat belongs to"
# Not in "all tools": only the app's own chat has it
ONLY_IF_ALLOWED = True
RUN_TOGETHER = ("workflow_guide", "list_app_workflows", "read_workflow", "workflow_run", "app_requirements")

PROMPT = (
    "This app can have workflows (labb's Studio): steps that run one after another, by hand, on a schedule, "
    "from a webhook, or when the app's server starts them, and that can call the app's own server (App request "
    "steps). When the user wants something done in steps, on a schedule or in the background, make a workflow "
    "with these tools rather than code for it: read workflow_guide first, then create_workflow, fix what it says "
    "is wrong with edit_workflow, try it with run_workflow, and publish_workflow once it works. The user sees "
    "each workflow as a diagram on the app's page (Workflows) and may change it there: read_workflow before "
    "changing one you made earlier. Workflows require what they call of the app's server (its workflow contract, GET "
    "/api/workflow-contract, and jobs for long work): when a workflow is broken or the user asks to fix one, run "
    "app_requirements and build what's unmet in the server; build_app also says what's still unmet. For the app's server to start one, it needs the app's \"workflows\" access, "
    "which the user turns on on the app's page (Labb), and the workflow published."
)

# Filled by the server (server/studio/mcp_server.py's toolset_tools)
TOOLS: list = []


def enabled() -> bool:
    return bool(TOOLS)

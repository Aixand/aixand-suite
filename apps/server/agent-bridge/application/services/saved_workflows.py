"""Materialize saved templates through Suite's existing project workflow host."""

from copy import deepcopy

from orchestration_mcp.errors import OrchestrationError


def native_graph(template, title):
    """Lower a native template to the project workflow operations Runner already owns."""
    dependencies = {step["id"]: step.get("depends_on", []) for step in template["steps"]}
    stages = {step["id"]: step for step in template["steps"]}
    steps, policies = [], {}
    emitted = set()
    while stages:
        ready = [name for name in stages if set(dependencies[name]) <= emitted]
        if not ready:
            raise OrchestrationError("validation", "Workflow dependencies contain a cycle")
        for name in ready:
            step = stages.pop(name)
            reports = {parent: result_ref(parent) for parent in dependencies[name]}
            steps.append({
                "kind": "operation", "id": name,
                "operation": {"id": "aixand.project.chat", "version": "1.0.0"},
                "inputs": {
                    "title": {"kind": "literal", "value": step["title"]},
                    "instruction": {"kind": "literal", "value": step["instruction"]},
                    "reports": {"kind": "object", "fields": reports},
                },
            })
            policies[name] = native_policy(step)
            emitted.add(name)
    context = native_policy(template)
    context["chatPolicies"] = policies
    for old, new in (("require_explicit_access", "requireExplicitAccess"), ("resource_capture", "resourceCapture")):
        if old in template:
            context[new] = template[old]
    return {
        "format": "aixand.workflow-graph", "version": 2, "context": context,
        "groups": {name: [name] for name in dependencies}, "dependencies": dependencies,
        "workflow": {
            "ir_version": "0.1", "name": title, "inputs": {},
            "body": {"kind": "sequence", "steps": steps},
            "outputs": {"result": {"type": {"kind": "json"}, "value": result_ref(template["delivery_step"])}},
        },
    }


def result_ref(name):
    return {"kind": "ref", "source": "step", "step": name, "output": "result"}


def native_policy(value):
    names = {
        "permission_mode": "permissionMode", "permission_source": "permissionSource",
        "profile_selection": "profileSelection", "profile_requirements": "profileRequirements",
        "sdk_approval_policy": "sdkApprovalPolicy",
    }
    policy = {output: value[field] for field, output in names.items() if value.get(field) is not None}
    if (policy.get("profileSelection") or {}).get("mode") == "inherit":
        policy.pop("profileSelection")
    if "permissionMode" in policy:
        policy.setdefault("permissionSource", "stage")
    return policy


async def prepare_saved_workflow(chats, source, args):
    template = args["workflow"]
    project_id = args["grant"]["projectId"]
    if source.get("projectId") != project_id:
        raise OrchestrationError("scope", "The assigned supervisor is outside the workflow grant's project")
    if template["format"] == "aixand.chat-workflow":
        if args["inputs"]:
            raise OrchestrationError("validation", "This native workflow template does not accept named inputs")
        if template.get("project_id") not in (None, project_id):
            raise OrchestrationError("scope", "The native template is bound to a different project")
        workflow = native_graph(template, args["title"])
        workflow["context"].update({name: template[name] for name in ("provider", "backend") if template.get(name)})
    else:
        workflow = deepcopy(template)
    context = workflow.setdefault("context", {})
    if context.get("projectId") not in (None, project_id):
        raise OrchestrationError("scope", "The saved graph is bound to a different project")
    context.pop("suiteRoute", None)
    context.update(originChatId=source["id"], projectId=project_id)
    steps = workflow.get("workflow", {}).get("body", {}).get("steps") or []
    if any(step.get("operation", {}).get("id") == "aixand.project.chat" for step in steps):
        if not project_id:
            raise OrchestrationError("scope", "Grant project chat workflows to a supervisor in a saved project")
        return await chats.workflows.execute("chat-workflow-prepare", {
            "key": args["operationId"], "workflow": workflow,
        })
    return workflow

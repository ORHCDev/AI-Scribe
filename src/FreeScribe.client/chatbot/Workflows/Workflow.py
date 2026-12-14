import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


@dataclass
class WorkflowContext:
    ai_conn: Any
    db_conn: Any
    oscar: Any
    vec_search: Any
    tools: Any
    conversation_history: list
    curr_demo: str
    prompts: dict
    memory_needed: bool = True
    verification_feedback: str = ""
    assumed_patient: bool = False
    assumed_patient_name: str = ""
    use_evidence_sidecar: bool = True
    evidence_dir: str | None = None

@dataclass
class WorkflowEntry:
    name: str
    description: str
    keywords: list[str]
    workflow_class: type
    manual_only: bool = False
    init_kwargs: dict = field(default_factory=dict)

@dataclass
class WorkflowResult:
    response: str
    sources: list | None = None
    metadata: dict | None = None

# this class is an abstract method of the actual workflows
class Workflow(ABC):
    @abstractmethod
    def run(self, user_input: str, context: WorkflowContext) -> WorkflowResult:
        pass

# stores all the workflow entrys, uses class method to act as a global state container
class WorkflowRegistry:
    _registry: dict[str, WorkflowEntry] = {}

    @classmethod
    def register(cls, name: str, description: str, keywords: list[str],
                 manual_only: bool = False, **init_kwargs):
        def decorator(workflow_cls: type[Workflow]):
            cls._registry[name] = WorkflowEntry(
                name=name,
                description=description,
                keywords=keywords,
                workflow_class=workflow_cls,
                manual_only=manual_only,
                init_kwargs=dict(init_kwargs),
            )
            return workflow_cls
        return decorator

    @classmethod
    def instantiate(cls, name: str) -> Workflow:
        if name not in cls._registry:
            raise KeyError(f"Workflow '{name}' not registered. Available: {list(cls._registry.keys())}")
        entry = cls._registry[name]
        return entry.workflow_class(**entry.init_kwargs)

    @classmethod
    def instantiate_all(cls) -> dict[str, Workflow]:
        return {name: cls.instantiate(name) for name in cls._registry}

    @classmethod
    def classify(cls, user_input: str, context: WorkflowContext) -> str:
        desc_str = "\n".join(
            f"{entry.name}: {entry.description} | Keywords: {', '.join(entry.keywords)}"
            for entry in cls._registry.values()
            if not entry.manual_only
        )
        history_str = "\n".join(context.conversation_history) if (context.conversation_history and context.memory_needed) else "None"
        prompt = context.prompts.get("workflow_prompt").format(
            workflow_protocol=context.prompts.get("workflow_protocol"),
            workflow_descriptions=desc_str,
            history=history_str,
            user_input=user_input
        )
        result = context.ai_conn.send_message(prompt)
        result = result.replace("```json", "").replace("```", "").replace("**JSON only**", "").strip()
        result_json = json.loads(result)
        workflow_type = result_json.get("workflow", "oscar_search").lower()
        entry = cls._registry.get(workflow_type)
        if entry is None or entry.manual_only:
            return "oscar_search"
        return workflow_type


def workflow(name: str, description: str, keywords: list[str],
             manual_only: bool = False, **init_kwargs):
    return WorkflowRegistry.register(
        name=name, description=description, keywords=keywords,
        manual_only=manual_only, **init_kwargs)
